#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"; require_gcloud
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

c_step "artifact registry ${REPO_NAME}"
gcloud artifacts repositories describe "$REPO_NAME" \
  --location="$REGION" --project="$PROJECT" >/dev/null 2>&1 \
  || gcloud artifacts repositories create "$REPO_NAME" \
       --repository-format=docker --location="$REGION" --project="$PROJECT" \
       --description="osnova service images"
c_ok "ready"

c_step "tests before build"
# In a clean environment: env.sh exports the job's settings, which pydantic-settings would rank
# above the tests' own. A deploy script must not be able to change a test's outcome.
( cd "$ROOT" && env -u ORC_TOKEN -u ORC_BASE_URL -u ORC_INSTANCE -u OSNOVA_INSTANCE -u TOPIC_PROJECT_ID \
    -u INGESTED_TOPIC -u DRY_RUN -u LOG_LEVEL \
    -u TASK_STATE_BUCKET -u TASK_STATE_OBJECT -u TASK_PAGES -u TASK_LIMIT \
    uv run --locked --extra dev python -m pytest -q ) || { c_err "tests failed — not building"; exit 1; }
c_ok "suite green"

c_step "build (linux/amd64)"
# Local rather than Cloud Build, as sync/grain; --platform because Cloud Run is amd64.
gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet >/dev/null 2>&1
docker build --platform=linux/amd64 -t "${IMAGE}:latest" "$ROOT" 2>&1 | tail -3
docker push "${IMAGE}:latest" 2>&1 | tail -2
c_ok "pushed ${IMAGE}:latest"

ARCH=$(docker image inspect "${IMAGE}:latest" --format '{{.Architecture}}' 2>/dev/null)
[[ "$ARCH" == "amd64" ]] && c_ok "image is amd64" \
  || { c_err "image is ${ARCH:-unknown}, Cloud Run needs amd64"; exit 1; }

gcloud artifacts repositories add-iam-policy-binding "$REPO_NAME" \
  --location="$REGION" --project="$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/artifactregistry.reader" \
  --quiet >/dev/null
c_ok "${READER_SA} may pull (repo-scoped)"
