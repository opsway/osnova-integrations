#!/usr/bin/env bash
# Push subscription, cron jobs, and the alerting that catches a lapsed watch.
#
# The freshness alarm is the important one. A lapsed Gmail watch produces no
# error anywhere — the service stays green while a mailbox silently stops
# flowing. Monitoring that only asks "are we erroring?" will never see it, so
# the alert here is built on absence of signal instead.

source "$(dirname "$0")/env.sh"
require_gcloud

SERVICE_URL="${SERVICE_URL:-$(cat "$(dirname "$0")/.service_url" 2>/dev/null || true)}"
[[ -n "$SERVICE_URL" ]] || { c_err "no service URL; run 40_deploy.sh first"; exit 1; }

# --- invoker rights ---------------------------------------------------------
c_step "invoker rights on $SERVICE_NAME"
for sa in "$PUSHER_SA_EMAIL" "$SCHEDULER_SA_EMAIL"; do
  gcloud run services add-iam-policy-binding "$SERVICE_NAME" \
    --project="$IDENTITY_PROJECT" --region="$REGION" \
    --member="serviceAccount:${sa}" \
    --role="roles/run.invoker" >/dev/null
  c_ok "invoker: $sa"
done

# --- Gmail push subscription ------------------------------------------------
c_step "push subscription for gmail-changes"
# Long ack deadline: a push may trigger a sizeable history delta. On failure
# the handler returns 5xx so Pub/Sub redelivers, which is safe because the
# checkpoint only advances after a successful publish.
if gcloud pubsub subscriptions describe "$GMAIL_SUB" \
     --project="$IDENTITY_PROJECT" >/dev/null 2>&1; then
  gcloud pubsub subscriptions update "$GMAIL_SUB" \
    --project="$IDENTITY_PROJECT" \
    --push-endpoint="${SERVICE_URL}/push" \
    --push-auth-service-account="$PUSHER_SA_EMAIL" \
    --ack-deadline=600 >/dev/null
  c_ok "updated subscription $GMAIL_SUB"
else
  gcloud pubsub subscriptions create "$GMAIL_SUB" \
    --project="$IDENTITY_PROJECT" \
    --topic="$GMAIL_TOPIC" \
    --push-endpoint="${SERVICE_URL}/push" \
    --push-auth-service-account="$PUSHER_SA_EMAIL" \
    --ack-deadline=600 \
    --message-retention-duration=1d
  c_ok "created push subscription $GMAIL_SUB -> ${SERVICE_URL}/push"
fi

# --- cron -------------------------------------------------------------------
c_step "cloud scheduler jobs"
mk_job() {
  local name="$1" schedule="$2" path="$3" desc="$4"
  local args=(
    --project="$IDENTITY_PROJECT"
    --location="$REGION"
    --schedule="$schedule"
    --time-zone="Europe/Berlin"
    --uri="${SERVICE_URL}${path}"
    --http-method=POST
    --oidc-service-account-email="$SCHEDULER_SA_EMAIL"
    --oidc-token-audience="$SERVICE_URL"
    --attempt-deadline=1800s
    --description="$desc"
  )
  if gcloud scheduler jobs describe "$name" \
       --project="$IDENTITY_PROJECT" --location="$REGION" >/dev/null 2>&1; then
    gcloud scheduler jobs update http "$name" "${args[@]}" >/dev/null
    c_ok "updated job $name ($schedule)"
  else
    gcloud scheduler jobs create http "$name" "${args[@]}" >/dev/null
    c_ok "created job $name ($schedule)"
  fi
}

# Renewal is idempotent, so this simply runs daily rather than trying to be
# clever about which watches are close to expiry.
mk_job "mailgraph-watch-renew" "0 3 * * *" "/cron/watch-renew" \
  "Renew Gmail watches before they lapse (they expire in ~7 days, silently)"

mk_job "mailgraph-directory-sync" "0 4 * * *" "/cron/directory-sync" \
  "New hires, departures, and OU opt-outs; backfills newly discovered mailboxes"

# Its real job is advancing every checkpoint, including on quiet mailboxes.
mk_job "mailgraph-reconcile-sweep" "0 5 * * 0" "/cron/reconcile-sweep" \
  "Weekly delta for every mailbox; keeps quiet checkpoints from ageing out"

mk_job "mailgraph-freshness-check" "17 * * * *" "/cron/freshness-check" \
  "Detect mailboxes that stopped receiving pushes (a lapsed watch throws no error)"

# The calendar lane: incremental sync of every in-scope calendar,
# then the "starting soon" window. The interval is also the reminder slack, so
# the service is told it (CALENDAR_CRON_INTERVAL_MINUTES) — both come from
# CALENDAR_CRON_MINUTES in env.sh, so they cannot drift apart.
mk_job "mailgraph-calendar-sync" "*/${CALENDAR_CRON_MINUTES} * * * *" "/cron/calendar-sync" \
  "Calendar changes and 'starting soon' for every in-scope mailbox"

# --- log-based metrics ------------------------------------------------------
c_step "log-based metrics"
mk_metric() {
  local name="$1" metric="$2" desc="$3"
  if gcloud logging metrics describe "$name" --project="$IDENTITY_PROJECT" >/dev/null 2>&1; then
    c_ok "metric $name exists"
  else
    gcloud logging metrics create "$name" \
      --project="$IDENTITY_PROJECT" \
      --description="$desc" \
      --log-filter="resource.type=\"cloud_run_revision\" AND jsonPayload.metric=\"${metric}\"" \
      >/dev/null
    c_ok "created metric $name"
  fi
}

mk_metric "mailgraph_resync"     "resync_total"        "Checkpoint aged out; automatic reconcile ran"
mk_metric "mailgraph_stale"      "stale_mailbox"       "Mailbox has received no push recently"
mk_metric "mailgraph_watch_fail" "watch_failed"        "Watch registration failed"
mk_metric "mailgraph_ingested"   "messages_ingested"   "Messages published to the graph queue"
mk_metric "mailgraph_unavail"    "mailbox_unavailable" "Mailbox not readable (suspended, or a Group)"
mk_metric "mailgraph_cal_published" "calendar_published"   "Calendar changes published"
mk_metric "mailgraph_cal_failed"    "calendar_sync_failed" "Calendar sync failed for a mailbox"
mk_metric "mailgraph_cal_resync"    "calendar_resync"      "Calendar syncToken expired; full sync ran"

c_step "alert policies"
c_ok "run ./deploy/55_alerts.sh — creates the notification channel and all four"
c_ok "policies, including the absence alert that watches the freshness watchdog"
