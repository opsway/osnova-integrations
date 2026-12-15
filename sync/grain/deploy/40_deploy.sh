#!/usr/bin/env bash
# A Cloud Run *job*, not a service.
#
# It lists recordings, publishes what changed on grain-ingested, and exits. No
# graph, no grain-changed, no Fleet doorbell since Mycelium's retirement. A service would
# need an HTTP listener it has no use for, and would be billed to sit idle
# waiting for a scheduler to poke it.
#
# Grain does offer webhooks — `recording_added`, `recording_updated`,
# `recording_deleted` — and they would make this a service with a public
# endpoint, an auth boundary and a delivery-failure story, in exchange for
# freshness this job already has at an hourly schedule.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "preflight"
gcloud secrets versions list "$GRAIN_TOKEN_SECRET_ID" --project="$PROJECT" \
  --filter='state:ENABLED' --format='value(name)' 2>/dev/null | grep -q . || {
  c_err "${GRAIN_TOKEN_SECRET_ID} has no version — run 10_identity.sh and add the token"
  exit 1
}
c_ok "grain token present"

[[ -n "$GRAIN_WORKSPACE" ]] || {
  c_err "GRAIN_WORKSPACE is empty — it is part of every uid"; exit 1; }
c_ok "workspace slug: ${GRAIN_WORKSPACE}"
[[ -n "$GRAIN_API_VERSION" ]] || {
  c_err "GRAIN_API_VERSION is empty — unpinned, Grain decides when behaviour changes"; exit 1; }
c_ok "api version pinned: ${GRAIN_API_VERSION}"
[[ -n "$JIRA_SITE" ]] || {
  c_err "JIRA_SITE is empty — it builds the uid of a project a tag names"; exit 1; }
c_ok "jira site slug: ${JIRA_SITE} (for tagged IN_PROJECT endpoints)"

# The stream is the job now, so everything it needs is required: its topic, the
# connector's push subscription (a topic without one discards what it is
# given), and its state database.
gcloud pubsub topics describe "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1 || {
  c_err "topic ${INGESTED_TOPIC} missing — run 20_topic.sh"; exit 1; }
gcloud pubsub subscriptions describe "$INGESTED_SUB" --project="$TOPIC_PROJECT" >/dev/null 2>&1 || {
  c_err "subscription ${INGESTED_SUB} missing — run connectors/osnova/deploy/50_subscriptions.sh"
  exit 1; }
gcloud firestore databases describe --database="$STREAM_DATABASE" --project="$PROJECT" \
  --quiet >/dev/null 2>&1 || {
  c_err "Firestore database ${STREAM_DATABASE} missing — run 25_state.sh"; exit 1; }
c_ok "stream: ${INGESTED_TOPIC} → ${INGESTED_SUB}, state in ${STREAM_DATABASE}"
c_ok "unseeded, it publishes nothing for history: the first full sweep seeds it silently"

case "$SKIP_RESTRICTED" in
  true)  c_ok "SKIP_RESTRICTED=true — recordings shared with named people stay out of Mind" ;;
  false) c_warn "SKIP_RESTRICTED=false — recordings shared with named people reach OSNOVA's Mind"
         c_warn "too: their title, participants, summary and action items, readable by the"
         c_warn "whole organisation (never the transcript)." ;;
  *)     c_err "SKIP_RESTRICTED is '${SKIP_RESTRICTED}' in the settings — set true or false"
         exit 1 ;;
esac
if [[ -n "$BASELINE_BEFORE" ]]; then
  # The job refuses a value that is not a date at start-up, so every run would fail: refuse here.
  python3 -c 'import sys, datetime
datetime.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))' "$BASELINE_BEFORE" \
    2>/dev/null || {
    c_err "BASELINE_BEFORE='${BASELINE_BEFORE}' is not an ISO-8601 date (2026-11-01, 2026-11-01T00:00:00Z)"
    exit 1; }
  c_warn "BASELINE_BEFORE=${BASELINE_BEFORE} — on every run, a recording the stream has never"
  c_warn "seen that started before it is remembered silently, never announced as recorded."
fi
if [[ -n "$SINCE" ]]; then
  c_warn "SINCE=${SINCE} — a fixed window on the job itself. Nothing outside it is"
  c_warn "read, and nothing is announced deleted. The nightly sweep overrides it, so this"
  c_warn "is for a deliberate one-off rather than for the deployed default."
fi
c_ok "hourly runs look back ${LOOKBACK_DAYS} days; the nightly sweep lists everything"
resolve_dry_run
if [[ "$DRY_RUN" == "true" ]]; then
  c_warn "DRY_RUN=true — the job will list and plan but publish and remember nothing."
  c_warn "Right for a first deploy; once a run reads right, redeploy with DRY_RUN=false."
fi

c_step "job ${JOB}"
ARGS=(
  --image="${IMAGE}:latest"
  --project="$PROJECT" --region="$REGION"
  --service-account="$READER_SA_EMAIL"
  --cpu=1 --memory=1Gi
  --max-retries=1
  --task-timeout=1800s
  --set-secrets="GRAIN_TOKEN=${GRAIN_TOKEN_SECRET_ID}:latest"
  --set-env-vars="GRAIN_WORKSPACE=${GRAIN_WORKSPACE}"
  --set-env-vars="GRAIN_API_VERSION=${GRAIN_API_VERSION}"
  --set-env-vars="JIRA_SITE=${JIRA_SITE}"
  --set-env-vars="^|^NOT_PEOPLE=${NOT_PEOPLE}"
  --set-env-vars="TOPIC_PROJECT_ID=${TOPIC_PROJECT}"
  --set-env-vars="SKIP_RESTRICTED=${SKIP_RESTRICTED}"
  --set-env-vars="INGESTED_TOPIC=${INGESTED_TOPIC}"
  --set-env-vars="STREAM_PROJECT_ID=${PROJECT}"
  --set-env-vars="STREAM_DATABASE=${STREAM_DATABASE}"
  # --set-env-vars and --set-secrets replace the job's whole environment and
  # secret set, so MCP_URL, GRAPH_PROJECT_ID, CHANGED_TOPIC, FULL, FLEET_* and
  # the Fleet App key go with this deploy, and every value the job keeps must be
  # listed here: BASELINE_BEFORE is the settings' (empty clears it).
  --set-env-vars="BASELINE_BEFORE=${BASELINE_BEFORE}"
  --set-env-vars="DRY_RUN=${DRY_RUN}"
  --set-env-vars="LOOKBACK_DAYS=${LOOKBACK_DAYS}"
  --set-env-vars="SINCE=${SINCE}"
  --set-env-vars="LOG_LEVEL=INFO"
)
if gcloud run jobs describe "$JOB" --project="$PROJECT" --region="$REGION" >/dev/null 2>&1; then
  gcloud run jobs update "$JOB" "${ARGS[@]}" >/dev/null
  c_ok "updated"
else
  gcloud run jobs create "$JOB" "${ARGS[@]}" >/dev/null
  c_ok "created"
fi

# 1Gi and one CPU, against github-sync's 4Gi and two. Nothing is cloned and
# nothing is written to disk: the whole corpus is a few hundred JSON records held
# once, and the largest thing in memory is the listing.
#
# Thirty minutes, sized for the sweep: a full listing of a workspace's thousands of
# recordings is hundreds of paced requests, then one Firestore read per recording. An hourly windowed
# run finishes in seconds.
#
# max-retries=1: a failed run is retried once and then left failed. Grain is the
# system of record and the next scheduled run reads it again, so grinding through
# retries buys nothing and hides a broken run behind eventual success.
c_ok "1 retry, 30 minute task timeout, 1Gi, 1 cpu"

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

c_step "nightly sweep — ${SWEEP_SCHEDULE} ${TIMEZONE}"
# The existence check, and the only run that may tombstone. `LOOKBACK_DAYS=0` is
# passed as a **per-execution override** rather than as a second job: the v2
# `:run` endpoint merges `overrides.containerOverrides[].env` over the job's
# environment for that execution only. One job, one image, two cadences, and nothing about the job's
# own configuration changes when this fires.
SWEEP_URI="https://run.googleapis.com/v2/projects/${PROJECT}/locations/${REGION}/jobs/${JOB}:run"
SWEEP_BODY='{"overrides":{"containerOverrides":[{"env":[{"name":"LOOKBACK_DAYS","value":"0"}]}]}}'

# Running a job *with an override* is a different permission from running it, and
# `roles/run.invoker` does not carry it: it holds `run.jobs.run` and not
# `run.jobs.runWithOverrides`. The sweep failed with a bare
# `status.code: 7` — PERMISSION_DENIED with no message anywhere — until this
# existed.
#
# A custom role rather than `roles/run.developer`, which would also let the
# scheduler *edit* the job. env.sh says the scheduler holds one permission,
# start this job; this is that sentence with the override verb added, and
# nothing else. Bound on the job, not the project.
ROLE_ID="${ROLE_ID:-runJobsInvokerWithOverrides}"
if ! gcloud iam roles describe "$ROLE_ID" --project="$PROJECT" >/dev/null 2>&1; then
  gcloud iam roles create "$ROLE_ID" --project="$PROJECT" \
    --title="Run a Cloud Run job, with overrides" \
    --description="run.jobs.run plus run.jobs.runWithOverrides. Nothing else — a scheduler that can edit a job is a scheduler worth compromising." \
    --permissions=run.jobs.run,run.jobs.runWithOverrides \
    --stage=GA >/dev/null
  c_ok "custom role ${ROLE_ID} created"
else
  c_ok "custom role ${ROLE_ID} exists"
fi
retry gcloud run jobs add-iam-policy-binding "$JOB" --project="$PROJECT" --region="$REGION" \
  --member="serviceAccount:${SCHEDULER_SA_EMAIL}" \
  --role="projects/${PROJECT}/roles/${ROLE_ID}" --quiet >/dev/null
c_ok "${SCHEDULER_SA} may run this job with an override, and still cannot edit it"
if gcloud scheduler jobs describe "${JOB}-sweep" --location="$REGION" --project="$PROJECT" >/dev/null 2>&1; then
  # `--update-headers` on update, `--headers` on create. The two subcommands
  # disagree, and only the update path is wrong on a second deploy — so this
  # failed nowhere until the sweep already existed.
  gcloud scheduler jobs update http "${JOB}-sweep" --location="$REGION" --project="$PROJECT" \
    --schedule="$SWEEP_SCHEDULE" --time-zone="$TIMEZONE" --uri="$SWEEP_URI" \
    --http-method=POST --update-headers="Content-Type=application/json" \
    --message-body="$SWEEP_BODY" \
    --oauth-service-account-email="$SCHEDULER_SA_EMAIL" >/dev/null
  c_ok "sweep updated"
else
  gcloud scheduler jobs create http "${JOB}-sweep" --location="$REGION" --project="$PROJECT" \
    --schedule="$SWEEP_SCHEDULE" --time-zone="$TIMEZONE" --uri="$SWEEP_URI" \
    --http-method=POST --headers="Content-Type=application/json" \
    --message-body="$SWEEP_BODY" \
    --oauth-service-account-email="$SCHEDULER_SA_EMAIL" >/dev/null
  c_ok "sweep created"
fi
c_ok "one full listing a night — the only run that can announce a deletion, and the one that seeds"


# No grant to mycelium-mcp: `resync` went with the MCP.

c_step "next"
echo "    run it now:  gcloud run jobs execute ${JOB} --project=${PROJECT} --region=${REGION} --wait"
echo "    read it:     ./deploy/99_verify.sh"
