#!/usr/bin/env bash
# Build and deploy to Cloud Run.
#
# PUBLIC: --ingress=all --allow-unauthenticated. GitHub POSTs from the internet and
# cannot present a Google OIDC token, so the HMAC check in signature.py is the whole
# boundary. An org that sets run.allowedIngress refuses that until it allows all ingress on
# this project (README, "Setting it up"; needs policyAdmin).
#
# A body is buffered before its HMAC can be checked, up to 25 MB (GitHub's cap), so
# memory is sized for concurrency × that: 10 × 25 MB in 1 GiB. Raising concurrency
# without memory reopens the DoS the ceiling exists to close.
#
# --no-cpu-throttling: a push that creates a branch is held PUSH_HOLD_SECONDS (120) in the
# process and published after the webhook was answered (pulls.py, OSNOVA-90). With CPU only
# during requests that timer, and the member directory's refresh, may not run until the next
# delivery. The one warm instance (MIN_INSTANCES) is then billed for its CPU while idle too.
#
# LOGIN_EMAILS goes with `|` as gcloud's delimiter: its values are addresses, so `@`
# can't be, and its pairs
# are comma-separated.

source "$(dirname "$0")/env.sh"
require_gcloud
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

[[ -n "$APP_ID" ]] || c_warn "APP_ID is empty: deliveries will go without people or CI context"

c_step "artifact registry"
if gcloud artifacts repositories describe "$REPO_NAME" --location="$REGION" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "repo exists"
else
  gcloud artifacts repositories create "$REPO_NAME" --repository-format=docker \
    --location="$REGION" --project="$PROJECT" --description="osnova service images"
  c_ok "created repo"
fi

c_step "build"
# Built remotely: Cloud Run needs linux/amd64.
gcloud builds submit "$ROOT" --tag="${IMAGE}:latest" --project="$PROJECT" --region="$REGION" \
  --suppress-logs 2>&1 | tail -3
c_ok "image pushed"

c_step "deploy $SERVICE (PUBLIC)"
gcloud run deploy "$SERVICE" \
  --image="${IMAGE}:latest" --project="$PROJECT" --region="$REGION" \
  --service-account="$READER_SA_EMAIL" \
  --allow-unauthenticated --ingress=all \
  --min-instances="$MIN_INSTANCES" --max-instances="$MAX_INSTANCES" \
  --cpu=1 --memory=1Gi --cpu-boost --no-cpu-throttling --concurrency=10 --timeout=30 \
  --set-env-vars="PROJECT_ID=${PROJECT},TOPIC_PROJECT_ID=${TOPIC_PROJECT},EVENTS_TOPIC=${EVENTS_TOPIC}" \
  --set-env-vars="APP_ID=${APP_ID},EXPECTED_ACCOUNT=${EXPECTED_ACCOUNT}" \
  --set-env-vars="WEBHOOK_SECRET_NAME=${WEBHOOK_SECRET_NAME},PRIVATE_KEY_NAME=${PRIVATE_KEY_NAME}" \
  --set-env-vars="^|^LOGIN_EMAILS=${LOGIN_EMAILS//;/,}" \
  --set-env-vars="^|^ORG_DOMAINS=${ORG_DOMAINS}" \
  --set-env-vars="LOG_LEVEL=INFO" \
  --quiet

URL=$(gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" \
  --format='value(status.url)')
echo "$URL" > "$(dirname "$0")/.service_url"
c_ok "public: $URL"

c_step "next"
echo "  The App's webhook URL: ${URL}/github/events"
echo "  Then: ./deploy/99_verify.sh, and connectors/osnova/deploy/50_subscriptions.sh"
