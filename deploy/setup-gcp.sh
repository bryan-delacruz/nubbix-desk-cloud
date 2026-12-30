#!/usr/bin/env bash
# Prepara Google Cloud una sola vez. Se puede repetir: lo que ya existe no se vuelve a crear.
# Lo ejecuta una persona con permisos de dueño; GitHub Actions solo publica versiones nuevas.
set -euo pipefail

PROJECT=nubbix-desk-cloud
REGION=us-central1
SERVICE=nubbix-desk
REPOSITORY=nubbix
GITHUB_REPO_ID=1513388726 # bryan-delacruz/nubbix-desk-cloud: el ID no cambia ni se puede reutilizar, el nombre sí

RUNTIME=desk-runtime@$PROJECT.iam.gserviceaccount.com
DEPLOYER=github-deployer@$PROJECT.iam.gserviceaccount.com
export CLOUDSDK_CORE_PROJECT=$PROJECT CLOUDSDK_CORE_DISABLE_PROMPTS=1

exists() { "$@" >/dev/null 2>&1; }

gcloud services enable run.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com \
  iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com
NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')

# Imágenes: se conservan las 3 últimas. Alcanza para volver atrás sin acumular almacenamiento.
exists gcloud artifacts repositories describe "$REPOSITORY" --location="$REGION" ||
  gcloud artifacts repositories create "$REPOSITORY" --location="$REGION" --repository-format=docker
gcloud artifacts repositories set-cleanup-policies "$REPOSITORY" --location="$REGION" --no-dry-run \
  --policy="$(dirname "$0")/image-cleanup.json"

# Dos identidades: una ejecuta la app y la otra la publica. Ninguna tiene claves descargables.
for account in desk-runtime github-deployer; do
  exists gcloud iam service-accounts describe "$account@$PROJECT.iam.gserviceaccount.com" ||
    gcloud iam service-accounts create "$account"
done

# Secretos: la app solo puede leer estos dos. La key de OpenAI se carga a mano (docs/deployment.md).
for secret in openai-api-key api-token; do
  exists gcloud secrets describe "$secret" || gcloud secrets create "$secret" --replication-policy=automatic
  gcloud secrets add-iam-policy-binding "$secret" --member="serviceAccount:$RUNTIME" \
    --role=roles/secretmanager.secretAccessor >/dev/null
done
exists gcloud secrets versions describe 1 --secret=api-token ||
  openssl rand -hex 32 | tr -d '\n' | gcloud secrets versions add api-token --data-file=-

# El servicio nace con una imagen de ejemplo: así los permisos se dan sobre este servicio y no sobre todo el proyecto.
exists gcloud run services describe "$SERVICE" --region="$REGION" ||
  gcloud run deploy "$SERVICE" --region="$REGION" --image=us-docker.pkg.dev/cloudrun/container/hello \
    --service-account="$RUNTIME" --max-instances=1 --no-allow-unauthenticated
# Público en la red: la API exige su propio token. Va aparte para que repetir el script lo corrija si falta.
gcloud run services add-iam-policy-binding "$SERVICE" --region="$REGION" \
  --member=allUsers --role=roles/run.invoker >/dev/null

# Permisos mínimos para publicar: subir imágenes, actualizar este servicio y usar la identidad de la app.
gcloud artifacts repositories add-iam-policy-binding "$REPOSITORY" --location="$REGION" \
  --member="serviceAccount:$DEPLOYER" --role=roles/artifactregistry.writer >/dev/null
gcloud run services add-iam-policy-binding "$SERVICE" --region="$REGION" \
  --member="serviceAccount:$DEPLOYER" --role=roles/run.developer >/dev/null
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME" \
  --member="serviceAccount:$DEPLOYER" --role=roles/iam.serviceAccountUser >/dev/null

# GitHub entra con un token temporal: solo este repositorio y solo por un push a main.
# Sin el evento, un workflow pull_request_target también pasaría, porque su ref es main.
exists gcloud iam workload-identity-pools describe github --location=global ||
  gcloud iam workload-identity-pools create github --location=global
provider=(--location=global --workload-identity-pool=github)
# Si ya existe se actualiza: un cambio en esta condición tiene que llegar a Google.
if exists gcloud iam workload-identity-pools providers describe actions "${provider[@]}"; then action=update-oidc; else action=create-oidc; fi
gcloud iam workload-identity-pools providers "$action" actions "${provider[@]}" \
  --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping=google.subject=assertion.sub,attribute.repository_id=assertion.repository_id \
  --attribute-condition="assertion.repository_id == '$GITHUB_REPO_ID' && assertion.ref == 'refs/heads/main' && assertion.event_name == 'push'"
gcloud iam service-accounts add-iam-policy-binding "$DEPLOYER" --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/$NUMBER/locations/global/workloadIdentityPools/github/attribute.repository_id/$GITHUB_REPO_ID" >/dev/null

echo "Listo. Falta cargar la key de OpenAI: mira docs/deployment.md"
