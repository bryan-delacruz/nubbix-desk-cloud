# Deployment

Every push to `main` that passes the tests is published to Google Cloud Run.

1. GitHub Actions gets a short-lived Google token (Workload Identity Federation). No cloud key is stored in GitHub.
2. It builds the image and pushes it to Artifact Registry.
3. It deploys the new version with no traffic and checks it: `/ready` must return `200`, and `/v1/ask` without a token must return `401`.
4. Only then does the new version receive all the traffic. If a check fails, the previous version keeps serving.

## First-time setup

Requires `gcloud`, logged in as an owner of the project. Run it before merging the workflow: the deploy job needs these resources.

```bash
deploy/setup-gcp.sh
```

Then store the OpenAI key. This reads it without showing it or saving it in the shell history:

```bash
read -rs KEY && printf %s "$KEY" | gcloud secrets versions add openai-api-key --data-file=- --project=nubbix-desk-cloud; unset KEY
```

## Roll back

List the versions, then send the traffic to an earlier one. Nothing is rebuilt.

```bash
gcloud run revisions list --service=nubbix-desk --region=us-central1 --project=nubbix-desk-cloud
gcloud run services update-traffic nubbix-desk --region=us-central1 --project=nubbix-desk-cloud --to-revisions=REVISION=100
```

Only the last 3 images are kept, including those of failed deployments, so an older version may no longer start. The next push to `main` publishes again: revert the faulty commit as well.

## Decisions

- **Two identities.** The app can only read its two secrets. The deployer can only push images, update this service and run it as the app. That is still enough to reach the app's secrets through the code it publishes, so review what is merged to `main`.
- **Google trusts only pushes to this repository's `main` branch.** The repository is matched by its numeric ID, which cannot be reused after a rename.
- **Secret versions are pinned.** To rotate a key, add a new version and change its number in the workflow. The new key then goes through the same checks, and older versions of the app keep the one they had.
- **One instance at most, zero when idle.** Limits and approvals live in memory. The first request after a pause waits for a cold start, which also rebuilds the indices.

## Known limitations

- Restarts lose conversations, pending approvals, tickets and the daily spending counter. The monthly limit on the OpenAI key is the real spending cap.
- During a deployment, the old and new versions run side by side for a moment, each with its own memory.
- The deployment checks do not call the LLM.
