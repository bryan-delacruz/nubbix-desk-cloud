"""Fachada de Nubbix Desk: corre el grafo para una consulta y arma la respuesta con su trayectoria.

Si el grafo se pausa para confirmar un ticket (human-in-the-loop), pregunta al `approver`
(la terminal en el CLI, una política fija en los evals) y retoma con Command(resume=...).
"""

import asyncio
import hashlib
import hmac
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from langgraph.types import Command

from agents.graph import initial_state
from mcp_server.validation import clean_email
from src.domain.errors import EmptyQueryError
from src.domain.models import DeskResponse
from src.domain.ports import Tracer

Approver = Callable[[dict], Awaitable[str]]
MAX_QUERY_CHARS = 2000
# Los prompts encierran la consulta en <consulta>...</consulta>: el empleado no puede cerrar la etiqueta.
CITATION = re.compile(r"\[([\w.\-]+\.md_\d+)\]")
DELIMITER = re.compile(r"</?\s*consulta\s*>", re.IGNORECASE)
MAX_RESUMES = 3  # una consulta propone a lo sumo un ticket; el margen evita un loop de reanudaciones


async def always_approve(_payload: dict) -> str:
    return "si"


async def deny_by_default(_payload: dict) -> str:
    return "no"


def pseudonym(email: str) -> str:
    """ID estable del empleado para Langfuse, sin exponer su email."""
    salt = os.getenv("LANGFUSE_PSEUDONYM_SALT", "")
    if salt:
        digest = hmac.new(salt.encode(), email.encode(), hashlib.sha256).hexdigest()[:12]
    else:
        digest = hashlib.sha256(email.encode()).hexdigest()[:12]
    return "emp-" + digest


def cited_sources(answer: str, retrieved: list[str]) -> list[str]:
    """Chunks citados en la respuesta que de verdad se recuperaron (una cita inventada no cuenta)."""
    return [chunk_id for chunk_id in dict.fromkeys(CITATION.findall(answer)) if chunk_id in retrieved]


def scoped_thread(user_id: str, thread_id: str) -> str:
    """El hilo pertenece a un empleado: otro con el mismo `thread_id` no comparte memoria."""
    return f"{user_id}:{thread_id}"


@dataclass(frozen=True)
class PendingApproval:
    """Consulta pausada a la espera de una persona. Se retoma con `NubbixDesk.resume`."""

    payload: dict
    query: str
    thread_id: str | None  # el que eligió quien llama; None = consulta suelta, sin memoria
    config: dict
    trace_id: str | None
    active_s: float  # tiempo de trabajo hasta la pausa: la espera de la persona no cuenta
    state: dict


class NubbixDesk:
    def __init__(self, graph, tracer: Tracer, tags: list[str] | None = None):
        self.graph = graph
        self.tracer = tracer
        self.tags = tags or []

    async def ask(self, query: str, employee_email: str, approver: Approver = deny_by_default,
                  thread_id: str | None = None) -> DeskResponse:
        """Corre la consulta completa: si se pausa, le pregunta al `approver` y la retoma."""
        result = await self.start(query, employee_email, thread_id)
        for _ in range(MAX_RESUMES):
            if isinstance(result, DeskResponse):
                return result
            result = await self.resume(result, await approver(result.payload))
        if isinstance(result, PendingApproval):
            await self.discard(result)
            return self._response({**result.state, "stop_reason": "cancelado_por_usuario"}, result.query, result.trace_id, result.active_s)
        return result

    async def start(self, query: str, employee_email: str, thread_id: str | None = None) -> DeskResponse | PendingApproval:
        """Corre hasta terminar o hasta que haga falta una aprobación (que puede llegar en otro request)."""
        employee_email = clean_email(employee_email)
        query = DELIMITER.sub("", query).strip()[:MAX_QUERY_CHARS]
        if not query:
            raise EmptyQueryError("La consulta está vacía")
        trace_id = self.tracer.new_trace_id()
        user_id = pseudonym(employee_email)
        config = {
            "configurable": {"thread_id": scoped_thread(user_id, thread_id) if thread_id else str(uuid.uuid4())},
            "callbacks": self.tracer.callbacks(trace_id),
            "run_name": "nubbix_desk",
            "metadata": {"langfuse_user_id": user_id, "langfuse_tags": ["nubbix-desk", *self.tags]},
        }
        return await self._advance(initial_state(query, employee_email), query, thread_id, config, trace_id, 0.0)

    async def resume(self, pending: PendingApproval, decision: str) -> DeskResponse | PendingApproval:
        # El límite de tiempo del grafo sigue desde lo ya trabajado, sin contar la espera.
        step = Command(resume=decision, update={"started_at": time.monotonic() - pending.active_s})
        return await self._advance(step, pending.query, pending.thread_id, pending.config, pending.trace_id, pending.active_s)

    async def discard(self, pending: PendingApproval) -> None:
        """Libera una consulta suelta que ya nadie va a retomar. Una conversación con nombre conserva su memoria."""
        if pending.thread_id is None:
            await self.graph.checkpointer.adelete_thread(pending.config["configurable"]["thread_id"])

    async def forget(self, employee_email: str, thread_id: str) -> None:
        """Borra la memoria de una conversación."""
        await self.graph.checkpointer.adelete_thread(scoped_thread(pseudonym(clean_email(employee_email)), thread_id))

    async def _advance(self, step, query: str, thread_id: str | None, config: dict, trace_id: str | None,
                       active_s: float) -> DeskResponse | PendingApproval:
        started = time.perf_counter()
        paused = False
        try:
            state = await self.graph.ainvoke(step, config)
            paused = bool(state.get("__interrupt__"))
        finally:
            if not paused:
                await self._compact(thread_id, config)
        await asyncio.to_thread(self.tracer.flush)  # hace red: no bloquea otras consultas
        active_s += time.perf_counter() - started
        if paused:
            return PendingApproval(state["__interrupt__"][0].value, query, thread_id, config, trace_id, active_s, state)
        return self._response(state, query, trace_id, active_s)

    async def _compact(self, thread_id: str | None, config: dict) -> None:
        """El checkpointer guarda cada paso y nunca borra: en un servidor, la memoria crecería con cada consulta.

        Al terminar solo hace falta el historial de la conversación, y nada si la consulta es suelta.
        """
        key = {"configurable": {"thread_id": config["configurable"]["thread_id"]}}
        history = (await self.graph.aget_state(key)).values.get("history") if thread_id else None
        await self.graph.checkpointer.adelete_thread(key["configurable"]["thread_id"])
        if history:
            await self.graph.aupdate_state(key, {"history": history}, as_node="finalize")

    @staticmethod
    def _response(state: dict, query: str, trace_id: str | None, active_s: float) -> DeskResponse:
        decision = state.get("route")
        return DeskResponse(
            query=query,
            route=[domain.value for domain in decision.domains] if decision else [],
            intent=decision.intent if decision else "unknown",
            answer=state.get("answer", ""),
            tools_used=state.get("tools_used", []),
            steps=state.get("steps", 0),
            stop_reason=state.get("stop_reason", "error"),
            cost_usd=round(state.get("cost_usd", 0.0), 6),
            latency_s=round(active_s, 2),
            sources=cited_sources(state.get("answer", ""), [s for r in state.get("results", []) for s in r.sources]),
            ticket_id=", ".join(state.get("ticket_ids", [])) or None,
            escalation=state.get("escalation"),
            trace_id=trace_id,
        )
