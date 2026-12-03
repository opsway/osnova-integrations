#!/usr/bin/env bash
# A Cloud Run *job*, not a service.
#
# The reader reads Odoo, publishes, and exits. A service would need an HTTP
# listener it has no use for, and would be billed to sit idle waiting for a
# scheduler to poke it. A job runs to completion and stops existing.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "preflight"
gcloud secrets versions list "$JIRA_KEY_SECRET_ID" --project="$PROJECT" \
  --filter='state:ENABLED' --format='value(name)' 2>/dev/null | grep -q . || {
  c_err "${JIRA_KEY_SECRET_ID} has no version — run 10_identity.sh and add the key"
  exit 1
}
c_ok "jira api token present"

gcloud pubsub topics describe "$CHANGED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1 || {
  c_err "topic ${CHANGED_TOPIC} missing — run 20_topic.sh"
  exit 1
}
c_ok "topic exists"

gcloud storage buckets describe "gs://${STATE_BUCKET}" --project="$PROJECT" >/dev/null 2>&1 || {
  c_err "state bucket ${STATE_BUCKET} missing — run 10_identity.sh"
  exit 1
}
c_ok "state bucket exists"

resolve_dry_run
if [[ "$DRY_RUN" == "true" ]]; then
  c_warn "DRY_RUN=true — the job will read and normalise but publish nothing."
  c_warn "Right for a first deploy; once a run reads right, redeploy with DRY_RUN=false."
fi

c_step "job ${JOB}"
ARGS=(
  --image="${IMAGE}:latest"
  --project="$PROJECT" --region="$REGION"
  --service-account="$READER_SA_EMAIL"
  --cpu=2 --memory=4Gi
  --max-retries=1
  --task-timeout=3600s
  --set-secrets="JIRA_API_KEY=${JIRA_KEY_SECRET_ID}:latest"
  --set-env-vars="JIRA_URL=${JIRA_URL}"
  --set-env-vars="JIRA_URLS=${JIRA_URLS}"
  --set-env-vars="JIRA_SITE=${JIRA_SITE}"
  --set-env-vars="JIRA_USER=${JIRA_USER}"
  --set-env-vars="PROJECTS=${PROJECTS}"
  --set-env-vars="TOPIC_PROJECT_ID=${TOPIC_PROJECT}"
  --set-env-vars="CHANGED_TOPIC=${CHANGED_TOPIC}"
  # Its own memory of what it published. No graph, no MCP, no
  # embeddings: --set-env-vars replaces the job's whole environment, so the old
  # MCP_URL, GRAPH_PROJECT_ID and EMBED_* go with this deploy.
  --set-env-vars="STATE_BUCKET=${STATE_BUCKET}"
  --set-env-vars="STATE_OBJECT=${STATE_OBJECT}"
  --set-env-vars="BASELINE_LOOKBACK_MINUTES=${BASELINE_LOOKBACK_MINUTES}"
  --set-env-vars="DRY_RUN=${DRY_RUN}"
  --set-env-vars="FULL=${FULL:-false}"
  --set-env-vars="LOG_LEVEL=INFO"
)
if gcloud run jobs describe "$JOB" --project="$PROJECT" --region="$REGION" >/dev/null 2>&1; then
  gcloud run jobs update "$JOB" "${ARGS[@]}" >/dev/null
  c_ok "updated"
else
  gcloud run jobs create "$JOB" "${ARGS[@]}" >/dev/null
  c_ok "created"
fi

# 4Gi, after 1Gi was killed twice by the OOM reaper on a full pass. The cause is
# structural rather than a bad guess at a number: `run` collects every envelope
# in one list and writes at the end, so peak memory scales with the corpus —
# every envelope, and the raw Jira rows they came from, held at once. Adding
# `issuelinks` beside `comment` was enough to cross the line.
#
# Raising the ceiling buys real headroom (this corpus needs well under 4Gi) but
# does not change the shape: a larger corpus will need it raised again. The
# durable fix is to write each chunk as it is fetched instead of accumulating,
# which is a restructure of `run` and is tracked separately.
#
# An hour, not Odoo's fifteen minutes.
# Both are sized for the first run rather than the steady state: a from-scratch
# load reads and writes every issue and comment in one pass. Afterwards the diff sees a handful of changed
# issues and the job finishes in seconds — but the run that has to succeed
# before any of the others matter is the first one.
#
# max-retries=1: a failed run is retried once and then left failed. Jira is the
# system of record and the next scheduled run reads it again, so grinding
# through retries buys nothing and hides a broken run behind eventual success.
c_ok "1 retry, 60 minute task timeout, 4Gi"

c_step "schedule — ${SCHEDULE} ${TIMEZONE}"
gcloud run jobs add-iam-policy-binding "$JOB" --project="$PROJECT" --region="$REGION" \
  --member="serviceAccount:${SCHEDULER_SA_EMAIL}" --role="roles/run.invoker" \
  --quiet >/dev/null
c_ok "${SCHEDULER_SA} may run this job, and nothing else"

URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/${JOB}:run"
if gcloud scheduler jobs describe "${JOB}-scheduled" --location="$REGION" --project="$PROJECT" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
    --schedule="$SCHEDULE" --time-zone="$TIMEZONE" --uri="$URI" --http-method=POST \
    --oauth-service-account-email="$SCHEDULER_SA_EMAIL" >/dev/null
  c_ok "schedule updated"
else
  gcloud scheduler jobs create http "${JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
    --schedule="$SCHEDULE" --time-zone="$TIMEZONE" --uri="$URI" --http-method=POST \
    --oauth-service-account-email="$SCHEDULER_SA_EMAIL" >/dev/null
  c_ok "schedule created"
fi


# No grant to mycelium-mcp: `resync` went with the MCP. A
# targeted refresh is now an operator's execution with RESYNC_UIDS set:
#   gcloud run jobs execute jira-sync --update-env-vars=RESYNC_UIDS=jira:<site>:issue:<KEY>

c_step "next"
echo "    run it now:  gcloud run jobs execute ${JOB} --project=${PROJECT} --region=${REGION} --wait"
echo "    read it:     ./deploy/99_verify.sh"
