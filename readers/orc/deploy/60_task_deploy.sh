#!/usr/bin/env bash
# orc-task-reader: a Cloud Run job every minute. It reads ORC's task events feed after its cursor
# (GET /api/admin/task-events, ADR-126), publishes every row on orc-ingested (kind task_event),
# moves the cursor and exits. The same image, token and topic as orc-reader (40_deploy.sh), run
# with `--args=tasks`.
#
# Before it: 10_identity.sh, 20_topic.sh, 30_build.sh, 50_task_state.sh, and osnova-connector
# deployed with the task_event handler (its /push/orc).
source "$(dirname "$0")/env.sh"; require_gcloud; load_task_settings
# resolve_dry_run reads this job's DRY_RUN, not orc-reader's.
JOB="$TASK_JOB"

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
gcloud storage buckets describe "gs://${TASK_STATE_BUCKET}" --project="$PROJECT" >/dev/null 2>&1 || {
  c_err "state bucket ${TASK_STATE_BUCKET} missing — run 50_task_state.sh"; exit 1; }
c_ok "state bucket exists"
gcloud artifacts docker images describe "${IMAGE}:latest" >/dev/null 2>&1 || {
  c_err "${IMAGE}:latest missing — run 30_build.sh"; exit 1; }
c_ok "image ${IMAGE}:latest"
resolve_dry_run
if [[ "$DRY_RUN" == "true" ]]; then
  c_warn "DRY_RUN=true — the job reads ORC's feed and logs its counts, and publishes nothing."
  c_warn "It keeps a cursor of its own (…/cursor.dry-run.json), never the live one, so the"
  c_warn "first publishing run starts at ORC's head. Redeploy with DRY_RUN=false once it reads right."
fi

c_step "job ${TASK_JOB}"
ARGS=(
  --image="${IMAGE}:latest"
  --args=tasks
  --project="$PROJECT" --region="$REGION"
  --service-account="$READER_SA_EMAIL"
  --cpu=1 --memory=512Mi
  --max-retries=0
  --task-timeout=180s
  --set-secrets="ORC_TOKEN=${ORC_TOKEN_SECRET_ID}:latest"
  --set-env-vars="ORC_BASE_URL=${ORC_BASE_URL}"
  --set-env-vars="ORC_INSTANCE=${ORC_INSTANCE}"
  --set-env-vars="OSNOVA_INSTANCE=${OSNOVA_INSTANCE}"
  --set-env-vars="TOPIC_PROJECT_ID=${TOPIC_PROJECT}"
  --set-env-vars="INGESTED_TOPIC=${INGESTED_TOPIC}"
  --set-env-vars="TASK_STATE_BUCKET=${TASK_STATE_BUCKET}"
  --set-env-vars="TASK_STATE_OBJECT=${TASK_STATE_OBJECT}"
  --set-env-vars="TASK_PAGES=${TASK_PAGES}"
  --set-env-vars="TASK_LIMIT=${TASK_LIMIT}"
  --set-env-vars="DRY_RUN=${DRY_RUN}"
  --set-env-vars="LOG_LEVEL=INFO"
)
if gcloud run jobs describe "$TASK_JOB" --project="$PROJECT" --region="$REGION" >/dev/null 2>&1; then
  gcloud run jobs update "$TASK_JOB" "${ARGS[@]}" >/dev/null
  c_ok "updated"
else
  gcloud run jobs create "$TASK_JOB" "${ARGS[@]}" >/dev/null
  c_ok "created"
fi
# No retry: the next minute is the retry, from the cursor the failed run left. Two runs that
# overlap cannot both move the cursor (its generation is a precondition).
c_ok "no retry, 3 minute timeout, 512Mi, 1 cpu"

c_step "schedule — ${TASK_SCHEDULE} UTC"
retry gcloud run jobs add-iam-policy-binding "$TASK_JOB" --project="$PROJECT" --region="$REGION" \
  --member="serviceAccount:${SCHEDULER_SA_EMAIL}" --role="roles/run.invoker" \
  --quiet >/dev/null
c_ok "${SCHEDULER_SA} may run this job"

URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/${TASK_JOB}:run"
VERB=create
gcloud scheduler jobs describe "${TASK_JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
  >/dev/null 2>&1 && VERB=update
gcloud scheduler jobs "$VERB" http "${TASK_JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
  --schedule="$TASK_SCHEDULE" --time-zone=UTC --uri="$URI" --http-method=POST \
  --oauth-service-account-email="$SCHEDULER_SA_EMAIL" >/dev/null
c_ok "schedule ${VERB}d"

c_step "next"
echo "    run it now:  gcloud run jobs execute ${TASK_JOB} --project=${PROJECT} --region=${REGION} --wait"
echo "    read it:     gcloud logging read 'resource.labels.job_name=\"${TASK_JOB}\"' \\"
echo "                   --project=${PROJECT} --limit=50 --format='value(jsonPayload)'"
