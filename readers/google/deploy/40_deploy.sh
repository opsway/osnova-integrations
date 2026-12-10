#!/usr/bin/env bash
# Build and deploy the ingest service to Cloud Run.
#
# Deployed private (--no-allow-unauthenticated): Cloud Run rejects unsigned
# requests at the edge, so nothing unauthenticated ever reaches the container.
# Ingress is additionally restricted to internal, which covers Pub/Sub and
# Cloud Scheduler in this same project. If push delivery ever 404s after a
# change here, re-run with INGRESS=all — auth is still enforced either way.

source "$(dirname "$0")/env.sh"
require_gcloud

INGRESS="${INGRESS:-internal}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# Fail closed on the scope config. `gcloud run deploy --set-env-vars` REPLACES
# the service's whole environment, so anything missing here is silently removed
# from the running service. An absent allowlist is not a smaller deployment —
# is_monitored() returns True for everything without one, so the service would
# read every mailbox in the domain that is not OU-excluded. That is the exact
# failure exists to prevent, arriving through the deploy script rather
# than through the code. env.sh refuses to go on when the settings leave
# MONITORED_MAILBOXES or EXCLUDED_MAILBOXES empty.
#
# The trap: exclusions are applied *after* the allowlist admits an address, so a mailbox
# added to the allowlist without leaving the exclusions reads as done and changes nothing.
mailboxes() { tr ',' '\n' <<<"$1" | tr -d ' ' | tr '[:upper:]' '[:lower:]' | sort -u; }
BOTH=$(comm -12 <(mailboxes "$MONITORED_MAILBOXES") <(mailboxes "$EXCLUDED_MAILBOXES") \
  | grep . || true)
if [[ -n "$BOTH" ]]; then
  c_err "in both MONITORED_MAILBOXES and EXCLUDED_MAILBOXES, so not read: ${BOTH//$'\n'/ }"
  exit 1
fi
if [[ "$MONITORED_MAILBOXES" == "*" ]]; then
  c_ok "allowlist: the whole domain (*), less the exclusions"
else
  c_ok "allowlist: $(tr ',' '\n' <<<"$MONITORED_MAILBOXES" | grep -c .) mailboxes"
fi
c_ok "excluded:  $(tr ',' '\n' <<<"$EXCLUDED_MAILBOXES" | grep -c .) mailboxes"

c_step "artifact registry"
if gcloud artifacts repositories describe "$REPO_NAME" \
     --location="$REGION" --project="$IDENTITY_PROJECT" >/dev/null 2>&1; then
  c_ok "repo $REPO_NAME exists"
else
  gcloud artifacts repositories create "$REPO_NAME" \
    --repository-format=docker \
    --location="$REGION" \
    --project="$IDENTITY_PROJECT" \
    --description="mailgraph ingest images"
  c_ok "created repo $REPO_NAME"
fi

c_step "build image via Cloud Build"
# Built remotely on purpose: Cloud Run needs linux/amd64 and the dev laptop is
# arm64, so a local docker build would produce an image that will not start.
gcloud builds submit "$ROOT" \
  --tag="${IMAGE}:latest" \
  --project="$IDENTITY_PROJECT" \
  --region="$REGION" \
  --suppress-logs 2>&1 | tail -5
c_ok "image pushed: ${IMAGE}:latest"

c_step "deploy Cloud Run service"
gcloud run deploy "$SERVICE_NAME" \
  --image="${IMAGE}:latest" \
  --project="$IDENTITY_PROJECT" \
  --region="$REGION" \
  --service-account="$RUNNER_SA_EMAIL" \
  --no-allow-unauthenticated \
  --ingress="$INGRESS" \
  --min-instances=0 \
  --max-instances=10 \
  --concurrency=8 \
  --cpu=1 \
  --memory=1Gi \
  --timeout=3600 \
  --set-env-vars="IDENTITY_PROJECT_ID=${IDENTITY_PROJECT}" \
  --set-env-vars="READER_SA_EMAIL=${READER_SA_EMAIL}" \
  --set-env-vars="TOPIC_PROJECT_ID=${TOPIC_PROJECT}" \
  --set-env-vars="INGESTED_TOPIC=${INGESTED_TOPIC}" \
  --set-env-vars="GMAIL_PUSH_TOPIC=${GMAIL_TOPIC_PATH}" \
  --set-env-vars="WORKSPACE_DOMAIN=${WORKSPACE_DOMAIN}" \
  --set-env-vars="DIRECTORY_ADMIN_EMAIL=${DIRECTORY_ADMIN_EMAIL}" \
  --set-env-vars="^|^EXCLUDED_ORG_UNITS=${EXCLUDED_ORG_UNITS}" \
  --set-env-vars="^|^EXCLUDED_MAILBOXES=${EXCLUDED_MAILBOXES}" \
  --set-env-vars="^|^MONITORED_MAILBOXES=${MONITORED_MAILBOXES}" \
  --set-env-vars="^|^EXCLUDED_EMAIL_PARTICIPANTS=${EXCLUDED_EMAIL_PARTICIPANTS}" \
  --set-env-vars="INITIAL_BACKFILL_DAYS=${INITIAL_BACKFILL_DAYS}" \
  --set-env-vars="INCLUDE_BODIES=${INCLUDE_BODIES}" \
  --set-env-vars="MAX_BODY_CHARS=${MAX_BODY_CHARS}" \
  --set-env-vars="STRIP_QUOTED_REPLIES=${STRIP_QUOTED_REPLIES}" \
  --set-env-vars="INCLUDE_THREAD_CONTEXT=${INCLUDE_THREAD_CONTEXT}" \
  --set-env-vars="MAX_THREAD_CONTEXT_CHARS=${MAX_THREAD_CONTEXT_CHARS}" \
  --set-env-vars="MAX_THREAD_MESSAGE_CHARS=${MAX_THREAD_MESSAGE_CHARS}" \
  --set-env-vars="COMPRESS_ABOVE_BYTES=${COMPRESS_ABOVE_BYTES}" \
  --set-env-vars="EMBED_PROJECT=${EMBED_PROJECT}" \
  --set-env-vars="EMBED_REGION=${EMBED_REGION}" \
  --set-env-vars="EMBED_MODEL=${EMBED_MODEL}" \
  --set-env-vars="CALENDAR_ENABLED=${CALENDAR_ENABLED}" \
  --set-env-vars="CALENDAR_TOPIC=${CALENDAR_TOPIC}" \
  --set-env-vars="CALENDAR_REMINDER_LEAD_MINUTES=${CALENDAR_REMINDER_LEAD_MINUTES}" \
  --set-env-vars="CALENDAR_CRON_INTERVAL_MINUTES=${CALENDAR_CRON_MINUTES}" \
  --set-env-vars="LOG_LEVEL=INFO"

SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" \
  --project="$IDENTITY_PROJECT" --region="$REGION" --format='value(status.url)')
c_ok "deployed: $SERVICE_URL"

echo
echo "  Service URL saved to deploy/.service_url"
echo "$SERVICE_URL" > "$(dirname "$0")/.service_url"

c_step "next"
echo "  ./deploy/50_schedulers.sh   wire push subscription + cron"
echo "  ./deploy/55_alerts.sh       notification channel + 4 alert policies"
echo "  ./deploy/60_test_pubsub.sh  prove the queue boundary holds"
echo "  ./deploy/99_verify.sh       audit the security posture"
