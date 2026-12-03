#!/usr/bin/env bash
# Cloud Monitoring notification channel + alert policies.
#
# Uses the Monitoring v3 REST API directly rather than `gcloud alpha monitoring`,
# so this needs no extra gcloud components.
#
# Four policies. The first two are the ones that matter operationally; the third
# is the one that keeps the first honest.
#
#   1. stale mailboxes      — the only detector for a silently lapsed Gmail watch
#   2. resync rate spike    — real breakage, as distinct from routine self-healing
#   3. freshness watchdog dead — because #1 is an absence-of-signal detector, and
#      if the freshness check stops running it emits zero stale events. Silence
#      would then be indistinguishable from health. This watches the watchdog.
#   4. watch registration failing — a failed watch means silent data loss
#
# Idempotent: matches on displayName and skips policies that already exist.

source "$(dirname "$0")/env.sh"
require_gcloud

# ALERT_EMAIL, where the alerts go, comes from the settings (env.sh).
API="https://monitoring.googleapis.com/v3/projects/${IDENTITY_PROJECT}"
TOKEN=$(gcloud auth print-access-token)
WORK="${TMPDIR:-/tmp}/mailgraph-alerts-$$"
mkdir -p "$WORK"
trap 'rm -rf "$WORK"' EXIT

api() {
  local method="$1" path="$2" body="${3:-}"
  if [[ -n "$body" ]]; then
    curl -sS -X "$method" "${API}${path}" \
      -H "Authorization: Bearer ${TOKEN}" \
      -H "Content-Type: application/json" \
      -d @"$body"
  else
    curl -sS -X "$method" "${API}${path}" -H "Authorization: Bearer ${TOKEN}"
  fi
}

# --- log-based metric for the watchdog heartbeat -----------------------------
c_step "log metric for the freshness heartbeat"
if gcloud logging metrics describe mailgraph_freshness_ran \
     --project="$IDENTITY_PROJECT" >/dev/null 2>&1; then
  c_ok "metric mailgraph_freshness_ran exists"
else
  gcloud logging metrics create mailgraph_freshness_ran \
    --project="$IDENTITY_PROJECT" \
    --description="Heartbeat: the freshness check ran. Absence means the watchdog died." \
    --log-filter='resource.type="cloud_run_revision" AND jsonPayload.metric="freshness_ran"' \
    >/dev/null
  c_ok "created metric mailgraph_freshness_ran"
fi

# --- notification channel ---------------------------------------------------
c_step "notification channel"
CHANNELS=$(api GET "/notificationChannels")
CHANNEL=$(echo "$CHANNELS" | python3 -c "
import json,sys
d=json.load(sys.stdin)
for c in d.get('notificationChannels',[]):
    if c.get('displayName')=='MailGraph Alerts':
        print(c['name']); break
" 2>/dev/null)

if [[ -n "$CHANNEL" ]]; then
  c_ok "channel exists: $CHANNEL"
else
  cat > "$WORK/channel.json" <<EOF
{
  "type": "email",
  "displayName": "MailGraph Alerts",
  "description": "Ingest pipeline alerts. Change or add channels freely; the policies reference this by name.",
  "labels": { "email_address": "${ALERT_EMAIL}" },
  "enabled": true
}
EOF
  RESP=$(api POST "/notificationChannels" "$WORK/channel.json")
  CHANNEL=$(echo "$RESP" | python3 -c "import json,sys;print(json.load(sys.stdin).get('name',''))" 2>/dev/null)
  if [[ -n "$CHANNEL" ]]; then
    c_ok "created email channel for ${ALERT_EMAIL}"
  else
    c_err "could not create channel: $(echo "$RESP" | head -c 300)"
    exit 1
  fi
fi

# --- policies ---------------------------------------------------------------
EXISTING=$(api GET "/alertPolicies" | python3 -c "
import json,sys
d=json.load(sys.stdin)
print('\n'.join(p.get('displayName','') for p in d.get('alertPolicies',[])))
" 2>/dev/null)

mk_policy() {
  local name="$1" file="$2"
  if echo "$EXISTING" | grep -qxF "$name"; then
    c_ok "policy exists: $name"
    return
  fi
  RESP=$(api POST "/alertPolicies" "$file")
  if echo "$RESP" | grep -q '"name"'; then
    c_ok "created policy: $name"
  else
    c_err "failed: $name -> $(echo "$RESP" | head -c 400)"
  fi
}

metric_filter() {
  echo "metric.type=\\\"logging.googleapis.com/user/$1\\\" AND resource.type=\\\"cloud_run_revision\\\""
}

# 1. stale mailboxes ---------------------------------------------------------
c_step "policy: stale mailboxes"
cat > "$WORK/p1.json" <<EOF
{
  "displayName": "MailGraph: mailboxes have stopped receiving pushes",
  "documentation": {
    "mimeType": "text/markdown",
    "content": "A Gmail watch expires in ~7 days and, when it lapses, Gmail simply stops publishing for that mailbox. No error, no failed request, nothing in the error rate. The service stays green while the mailbox silently stops flowing into the graph.\n\nAbsence of push notifications is the ONLY observable symptom, which is why this alert exists.\n\n**Triage**\n1. Check the stale mailbox list: \`gcloud logging read 'jsonPayload.metric=\"stale_mailbox\"' --freshness=2h\`\n2. Look at \`watch_expiry\` in the log labels. If it is in the past, renewal is failing.\n3. Force a renewal: \`gcloud scheduler jobs run mailgraph-watch-renew --location=${REGION}\`\n4. If renewal fails, check that the gmail-changes topic still grants roles/pubsub.publisher to gmail-api-push@system.gserviceaccount.com.\n\nA newly onboarded or genuinely idle mailbox can appear here legitimately, which is why the threshold is >3 rather than >0."
  },
  "combiner": "OR",
  "conditions": [{
    "displayName": "more than 3 stale mailboxes in an hour",
    "conditionThreshold": {
      "filter": "$(metric_filter mailgraph_stale)",
      "aggregations": [{
        "alignmentPeriod": "3600s",
        "perSeriesAligner": "ALIGN_SUM",
        "crossSeriesReducer": "REDUCE_SUM"
      }],
      "comparison": "COMPARISON_GT",
      "thresholdValue": 3,
      "duration": "0s",
      "trigger": { "count": 1 }
    }
  }],
  "notificationChannels": ["${CHANNEL}"],
  "alertStrategy": { "autoClose": "604800s" },
  "severity": "WARNING"
}
EOF
mk_policy "MailGraph: mailboxes have stopped receiving pushes" "$WORK/p1.json"

# 2. resync rate ------------------------------------------------------------
c_step "policy: resync rate spike"
cat > "$WORK/p2.json" <<EOF
{
  "displayName": "MailGraph: resync rate spike",
  "documentation": {
    "mimeType": "text/markdown",
    "content": "A resync means a mailbox's historyId aged out of Gmail's change-log window, so the incremental delta was lost and a bounded rescan ran instead.\n\n**A steady trickle of these is healthy** — it is the pipeline self-healing, and quiet mailboxes are the ones most prone to it. This alerts on the RATE, not on individual events, precisely so it does not page anyone for normal operation.\n\nA spike means something real: the service was down for more than a day, a deploy broke, or the checkpoint write path is failing.\n\n**Triage**\n1. \`gcloud logging read 'jsonPayload.metric=\"resync_total\"' --freshness=6h\`\n2. Check for a gap in Cloud Run request logs — an outage longer than Gmail's history window guarantees this.\n3. Confirm Firestore writes are succeeding; a failing checkpoint write causes repeat resyncs of the same mailboxes."
  },
  "combiner": "OR",
  "conditions": [{
    "displayName": "more than 10 resyncs per hour",
    "conditionThreshold": {
      "filter": "$(metric_filter mailgraph_resync)",
      "aggregations": [{
        "alignmentPeriod": "3600s",
        "perSeriesAligner": "ALIGN_SUM",
        "crossSeriesReducer": "REDUCE_SUM"
      }],
      "comparison": "COMPARISON_GT",
      "thresholdValue": 10,
      "duration": "0s",
      "trigger": { "count": 1 }
    }
  }],
  "notificationChannels": ["${CHANNEL}"],
  "alertStrategy": { "autoClose": "604800s" },
  "severity": "WARNING"
}
EOF
mk_policy "MailGraph: resync rate spike" "$WORK/p2.json"

# 3. the watchdog's watchdog -------------------------------------------------
c_step "policy: freshness watchdog stopped running"
cat > "$WORK/p3.json" <<EOF
{
  "displayName": "MailGraph: freshness watchdog stopped running",
  "documentation": {
    "mimeType": "text/markdown",
    "content": "**This is the policy that keeps the stale-mailbox alert honest.**\n\nThe stale-mailbox detector works on absence of signal. That leaves a hole: if the hourly freshness check stops running, it emits zero stale events, and the stale alert stays quiet forever. Silence would be indistinguishable from a healthy fleet, and mailboxes could stop flowing for weeks unnoticed.\n\nSo the freshness check emits a heartbeat on every run, and this watches for its absence.\n\n**Triage**\n1. \`gcloud scheduler jobs describe mailgraph-freshness-check --location=${REGION}\`\n2. Check its last attempt result; a 5xx from Cloud Run means the service is broken, not the schedule.\n3. \`gcloud scheduler jobs run mailgraph-freshness-check --location=${REGION}\` to force one.\n4. If the job is fine but no heartbeat lands, check that mailgraph-cron@ still holds roles/run.invoker.\n\nNote: the freshness check runs hourly at :17, so a 2-hour absence window means one missed run is tolerated and two are not."
  },
  "combiner": "OR",
  "conditions": [{
    "displayName": "no freshness heartbeat for 2 hours",
    "conditionAbsent": {
      "filter": "$(metric_filter mailgraph_freshness_ran)",
      "aggregations": [{
        "alignmentPeriod": "3600s",
        "perSeriesAligner": "ALIGN_SUM",
        "crossSeriesReducer": "REDUCE_SUM"
      }],
      "duration": "7200s",
      "trigger": { "count": 1 }
    }
  }],
  "notificationChannels": ["${CHANNEL}"],
  "alertStrategy": { "autoClose": "604800s" },
  "severity": "ERROR"
}
EOF
mk_policy "MailGraph: freshness watchdog stopped running" "$WORK/p3.json"

# 4. watch registration failures --------------------------------------------
c_step "policy: watch registration failing"
cat > "$WORK/p4.json" <<EOF
{
  "displayName": "MailGraph: watch registration failing",
  "documentation": {
    "mimeType": "text/markdown",
    "content": "A watch that cannot be registered means that mailbox will stop delivering push notifications once its current watch expires — silent data loss, on a delay.\n\n**Most common cause by far:** the gmail-changes topic no longer grants roles/pubsub.publisher to gmail-api-push@system.gserviceaccount.com. The Gmail error does not mention the topic, so check it first.\n\nOther causes: the user is suspended, the account is a Google Group (Groups have no impersonable mailbox), or the domain-wide delegation entry was removed or lost a scope.\n\n**Triage**\n1. \`gcloud logging read 'jsonPayload.metric=\"watch_failed\"' --freshness=24h\`\n2. \`gcloud pubsub topics get-iam-policy gmail-changes --project=${IDENTITY_PROJECT}\`\n3. Check whether the affected addresses are Groups rather than users."
  },
  "combiner": "OR",
  "conditions": [{
    "displayName": "more than 2 watch failures in an hour",
    "conditionThreshold": {
      "filter": "$(metric_filter mailgraph_watch_fail)",
      "aggregations": [{
        "alignmentPeriod": "3600s",
        "perSeriesAligner": "ALIGN_SUM",
        "crossSeriesReducer": "REDUCE_SUM"
      }],
      "comparison": "COMPARISON_GT",
      "thresholdValue": 2,
      "duration": "0s",
      "trigger": { "count": 1 }
    }
  }],
  "notificationChannels": ["${CHANNEL}"],
  "alertStrategy": { "autoClose": "604800s" },
  "severity": "WARNING"
}
EOF
mk_policy "MailGraph: watch registration failing" "$WORK/p4.json"

# --- summary ----------------------------------------------------------------
c_step "policies now configured"
api GET "/alertPolicies" | python3 -c "
import json,sys
d=json.load(sys.stdin)
for p in d.get('alertPolicies',[]):
    cond = p['conditions'][0]
    kind = 'ABSENCE' if 'conditionAbsent' in cond else 'threshold'
    print(f\"  [{p.get('severity','-'):8}] {p['displayName']}  ({kind})\")
"

c_warn "The absence policy (#3) needs its metric to have produced at least one"
c_warn "data point before it can detect absence — a time series must exist to go"
c_warn "missing. It becomes effective after the first freshness check runs."
