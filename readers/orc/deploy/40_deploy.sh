#!/usr/bin/env bash
# A Cloud Run job, hourly: it reads ORC's AI usage report and its org-token expiry report
# Publishes a record per organization in scope and per token on orc-ingested,
# and exits. A job rather than a service: ORC pushes nothing,
# so there is nothing to listen for.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "preflight"
gcloud secrets versions list "$ORC_TOKEN_SECRET_ID" --project="$PROJECT" \
  --filter='state:ENABLED' --format='value(name)' 2>/dev/null | grep -q . || {
  c_err "${ORC_TOKEN_SECRET_ID} has no version — run 10_identity.sh and add the token"; exit 1; }
c_ok "ORC token present"
gcloud pubsub topics describe "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1 || {
  c_err "topic ${INGESTED_TOPIC} missing — run 20_topic.sh"; exit 1; }
gcloud pubsub subscriptions describe "$INGESTED_SUB" --project="$TOPIC_PROJECT" >/dev/null 2>&1 || {
  c_err "subscription ${INGESTED_SUB} missing — deploy osnova-connector with /push/orc, then run"
  c_err "connectors/osnova/deploy/50_subscriptions.sh"; exit 1; }
c_ok "stream: ${INGESTED_TOPIC} → ${INGESTED_SUB}"
resolve_dry_run
if [[ "$DRY_RUN" == "true" ]]; then
  c_warn "DRY_RUN=true — the job reads ORC and logs what it would publish, and publishes nothing."
  c_warn "Right for a first deploy; once a run reads right, redeploy with DRY_RUN=false."
fi

c_step "job ${JOB}"
ARGS=(
  --image="${IMAGE}:latest"
  --project="$PROJECT" --region="$REGION"
  --service-account="$READER_SA_EMAIL"
  --cpu=1 --memory=512Mi
  --max-retries=1
  --task-timeout=300s
  --set-secrets="ORC_TOKEN=${ORC_TOKEN_SECRET_ID}:latest"
  --set-env-vars="ORC_BASE_URL=${ORC_BASE_URL}"
  --set-env-vars="ORC_INSTANCE=${ORC_INSTANCE}"
  --set-env-vars="OSNOVA_INSTANCE=${OSNOVA_INSTANCE}"
  --set-env-vars="TOPIC_PROJECT_ID=${TOPIC_PROJECT}"
  --set-env-vars="INGESTED_TOPIC=${INGESTED_TOPIC}"
  --set-env-vars="DRY_RUN=${DRY_RUN}"
  --set-env-vars="LOG_LEVEL=INFO"
)
if gcloud run jobs describe "$JOB" --project="$PROJECT" --region="$REGION" >/dev/null 2>&1; then
  gcloud run jobs update "$JOB" "${ARGS[@]}" >/dev/null
  c_ok "updated"
else
  gcloud run jobs create "$JOB" "${ARGS[@]}" >/dev/null
  c_ok "created"
fi
# One retry: ORC is the record and the next hour reads it again.
c_ok "1 retry, 5 minute timeout, 512Mi, 1 cpu"

c_step "schedule — ${SCHEDULE} ${TIMEZONE}"
retry gcloud run jobs add-iam-policy-binding "$JOB" --project="$PROJECT" --region="$REGION" \
  --member="serviceAccount:${SCHEDULER_SA_EMAIL}" --role="roles/run.invoker" \
  --quiet >/dev/null
c_ok "${SCHEDULER_SA} may run this job, and nothing else"

URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/${JOB}:run"
VERB=create
gcloud scheduler jobs describe "${JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
  >/dev/null 2>&1 && VERB=update
gcloud scheduler jobs "$VERB" http "${JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
  --schedule="$SCHEDULE" --time-zone="$TIMEZONE" --uri="$URI" --http-method=POST \
  --oauth-service-account-email="$SCHEDULER_SA_EMAIL" >/dev/null
c_ok "schedule ${VERB}d"

c_step "next"
echo "    run it now:  gcloud run jobs execute ${JOB} --project=${PROJECT} --region=${REGION} --wait"
echo "    read it:     gcloud logging read 'resource.labels.job_name=\"${JOB}\"' \\"
echo "                   --project=${PROJECT} --limit=50 --format='value(jsonPayload)'"
