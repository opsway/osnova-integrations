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
# In a clean environment. env.sh exports the reader's own settings — DRY_RUN,
# JIRA_URL and the rest — and pydantic-settings ranks a real environment
# variable above the dotenv file, so running the suite from here would test the
# deploy's configuration rather than the code. A deploy script must not be able
# to change a test's outcome.
( cd "$ROOT" && env -u JIRA_URL -u JIRA_URLS -u JIRA_SITE -u JIRA_USER -u PROJECTS \
    -u JIRA_API_KEY -u TOPIC_PROJECT_ID -u CHANGED_TOPIC -u DRY_RUN \
    -u STATE_BUCKET -u STATE_OBJECT -u BASELINE_LOOKBACK_MINUTES \
    -u MODELS -u BATCH_SIZE -u LOG_LEVEL \
    uv run --locked --extra dev pytest -q ) || { c_err "tests failed — not building"; exit 1; }
c_ok "suite green"

c_step "build (linux/amd64)"
# Local rather than Cloud Build: a project created after Google retired the
# legacy Cloud Build default service account cannot submit a build without an
# explicit --service-account and an actAs grant.
#
# --platform is not optional. Dev laptops are arm64, Cloud Run is amd64, and an
# arm64 image deploys fine and then dies at exec with a format error.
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
