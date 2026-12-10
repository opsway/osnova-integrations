#!/usr/bin/env bash
# The push subscriptions: email (message-ingested), Jira (jira-changed), calendar
# (calendar-ingested), Grain (grain-ingested), GitHub (github-ingested) and ORC (orc-ingested) →
# the connector, each with its dead-letter topic. The service's PUSH_AUDIENCE is the service URL,
# so every endpoint is pushed with that one audience, which the service checks.
# Re-running is safe: existing subscriptions are updated, a missing one (grain, the first time)
# is created. The topic must exist first (sync/grain/deploy/20_topic.sh,
# readers/github/deploy/10_identities.sh, readers/orc/deploy/20_topic.sh).
# New subscriptions start from now (SEEK_FROM, an RFC 3339 time, overrides it).
# A second subscription on jira-changed, jira-changed-support, takes OSNOVA support
# tickets to each client's own Mind, filtered to project SUPPORT_PROJECT on JIRA_SITE. Pub/Sub
# can't change a subscription's filter: a new one is a delete and a create (the script says so).
# Only the streams STREAMS names are subscribed (a second deployment, CONNECTOR=<name>: its own
# subscriptions, e.g. email, calendar and grain alone); one it leaves out that exists is named,
# for a person to delete.

source "$(dirname "$0")/env.sh"
require_gcloud

url="$(service_url)"
[[ -n "$url" ]] || { c_err "the service isn't deployed: run 40_deploy.sh"; exit 1; }
number="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
agent="serviceAccount:service-${number}@gcp-sa-pubsub.iam.gserviceaccount.com"

# --expiration-period=never: the default deletes a subscription 31 days after its
# last delivery, and a quiet stream (grain-ingested before its first recording)
# would lose its only consumer silently. These are the topics' only subscriptions since
# Mycelium's retirement.
subscribe() {
  local topic="$1" sub="$2" dead="$3" path="$4" filter="${5:-}"
  c_step "$sub ($topic → $path)"
  gcloud pubsub topics describe "$dead" --project="$PROJECT" >/dev/null 2>&1 \
    || gcloud pubsub topics create "$dead" --project="$PROJECT" --message-retention-duration=31d
  gcloud pubsub topics add-iam-policy-binding "$dead" --project="$PROJECT" --member="$agent" --role="roles/pubsub.publisher" >/dev/null
  if gcloud pubsub subscriptions describe "$sub" --project="$PROJECT" >/dev/null 2>&1; then
    gcloud pubsub subscriptions update "$sub" --project="$PROJECT" --push-endpoint="${url}${path}" \
      --push-auth-service-account="$PUSH_SA_EMAIL" --push-auth-token-audience="$url" \
      --expiration-period=never >/dev/null
    c_ok "updated"
    if [[ "$(gcloud pubsub subscriptions describe "$sub" --project="$PROJECT" --format='value(filter)')" != "$filter" ]]; then
      c_err "its filter isn't \"$filter\": delete $sub and run this again to make it anew"
    fi
  else
    gcloud pubsub subscriptions create "$sub" --project="$PROJECT" --topic="$topic" \
      --push-endpoint="${url}${path}" --push-auth-service-account="$PUSH_SA_EMAIL" --push-auth-token-audience="$url" \
      --ack-deadline=60 --min-retry-delay=30s --max-retry-delay=600s \
      --dead-letter-topic="$dead" --max-delivery-attempts=10 \
      --expiration-period=never ${filter:+--message-filter="$filter"} >/dev/null
    c_ok "created, from now"
    if [[ -n "${SEEK_FROM:-}" ]]; then
      gcloud pubsub subscriptions seek "$sub" --project="$PROJECT" --time="$SEEK_FROM" >/dev/null
      c_ok "seeked to $SEEK_FROM"
    fi
  fi
  gcloud pubsub subscriptions add-iam-policy-binding "$sub" --project="$PROJECT" --member="$agent" --role="roles/pubsub.subscriber" >/dev/null
}

# A stream STREAMS names is subscribed; one it leaves out is not, and if its subscription exists
# (pushing to a service that now refuses it) the script says so.
stream() {
  local name="$1" sub="$3"
  if streams_has "$name"; then
    subscribe "${@:2}"
  elif gcloud pubsub subscriptions describe "$sub" --project="$PROJECT" >/dev/null 2>&1; then
    c_err "$sub exists, but STREAMS ($STREAMS) leaves out $name: delete it"
  fi
}

c_step "$DEPLOYMENT: streams $STREAMS"
stream email "$EMAIL_TOPIC" "$EMAIL_SUB" "$EMAIL_DEAD" "/push/email"
stream jira "$JIRA_TOPIC" "$JIRA_SUB" "$JIRA_DEAD" "/push/jira"
stream calendar "$CALENDAR_TOPIC" "$CALENDAR_SUB" "$CALENDAR_DEAD" "/push/calendar"
stream grain "$GRAIN_TOPIC" "$GRAIN_SUB" "$GRAIN_DEAD" "/push/grain"
stream github "$GITHUB_TOPIC" "$GITHUB_SUB" "$GITHUB_DEAD" "/push/github"
stream orc "$ORC_TOPIC" "$ORC_SUB" "$ORC_DEAD" "/push/orc"
# Only project SUPPORT_PROJECT's issues, comments and changes on JIRA_SITE: jira-sync's `uid`
# attribute (jira:<site>:<kind>:<KEY>-…). The rest of jira-changed never reaches the service.
support_filter=""
for kind in issue comment change; do
  support_filter+="${support_filter:+ OR }hasPrefix(attributes.uid, \"jira:${JIRA_SITE}:${kind}:${SUPPORT_PROJECT}-\")"
done
stream jira-support "$JIRA_TOPIC" "$SUPPORT_SUB" "$SUPPORT_DEAD" "/push/jira-support" "$support_filter"
