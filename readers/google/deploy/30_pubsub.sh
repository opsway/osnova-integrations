#!/usr/bin/env bash
# Pub/Sub topics and the cross-project boundary.
#
# Three topics, two projects:
#
#   gmail-changes      identity project. Google's gmail-api-push@ publishes
#                      here; a push subscription delivers to Cloud Run.
#
#   message-ingested   TOPIC_PROJECT. The ingest runner
#                      publishes across the project boundary; osnova-connector
#                      receives it by push (`message-ingested-osnova`, created by
#                      connectors/osnova/deploy/50_subscriptions.sh).
#
#   calendar-ingested  beside message-ingested. Calendar changes and "starting
#                      soon", same publisher, same consumer.
#
# No pull subscription is created here. `message-ingested-enricher`, the graph's
# pull subscription, is gone with Mycelium: a pull subscription is
# a copy of every mail body anyone granted subscriber on it can read.
#
# Every grant below is topic- or subscription-scoped, never project-scoped.
# A project-level roles/pubsub.publisher would let the ingest side publish to
# anything in the graph project, which defeats the point.

source "$(dirname "$0")/env.sh"
require_gcloud

mk_topic() {
  local topic="$1" project="$2" retention="${3:-}"
  if gcloud pubsub topics describe "$topic" --project="$project" >/dev/null 2>&1; then
    c_ok "topic $topic exists in $project"
  else
    # shellcheck disable=SC2086
    gcloud pubsub topics create "$topic" --project="$project" \
      ${retention:+--message-retention-duration="$retention"}
    c_ok "created topic $topic in $project"
  fi
}

# --- 1. Gmail push topic (identity project) ---------------------------------
c_step "gmail-changes topic in $IDENTITY_PROJECT"
mk_topic "$GMAIL_TOPIC" "$IDENTITY_PROJECT" "1d"

# Without this exact grant, users.watch() fails with an error that does not
# mention the topic at all. It is the single most common setup failure.
gcloud pubsub topics add-iam-policy-binding "$GMAIL_TOPIC" \
  --project="$IDENTITY_PROJECT" \
  --member="serviceAccount:${GMAIL_PUSH_SA}" \
  --role="roles/pubsub.publisher" >/dev/null
c_ok "granted publisher to ${GMAIL_PUSH_SA} (required by users.watch)"

# --- 2. Ingest queue (graph project) ----------------------------------------
c_step "message-ingested topic in $TOPIC_PROJECT"
# 7-day retention so the connector can be paused, redeployed, or replayed
# without losing records.
mk_topic "$INGESTED_TOPIC" "$TOPIC_PROJECT" "7d"

# Cross-project publish: topic-scoped, one identity, nothing else.
gcloud pubsub topics add-iam-policy-binding "$INGESTED_TOPIC" \
  --project="$TOPIC_PROJECT" \
  --member="serviceAccount:${RUNNER_SA_EMAIL}" \
  --role="roles/pubsub.publisher" >/dev/null
c_ok "ingest runner may publish to $INGESTED_TOPIC (topic-scoped only)"

# --- 2b. Calendar changes (graph project) ----------------------------
c_step "$CALENDAR_TOPIC topic in $TOPIC_PROJECT"
# Same shape as message-ingested: 7-day retention, one publisher, topic-scoped.
# Its subscriber creates its own subscription: osnova-connector
# (calendar-ingested-osnova). Create it before the first calendar run.
mk_topic "$CALENDAR_TOPIC" "$TOPIC_PROJECT" "7d"
gcloud pubsub topics add-iam-policy-binding "$CALENDAR_TOPIC" \
  --project="$TOPIC_PROJECT" \
  --member="serviceAccount:${RUNNER_SA_EMAIL}" \
  --role="roles/pubsub.publisher" >/dev/null
c_ok "ingest runner may publish to $CALENDAR_TOPIC (topic-scoped only)"

# --- 4. Lock out external principals ----------------------------------------
c_step "org policy: domain restricted sharing on $TOPIC_PROJECT"
# Opt-in. This script is re-run to add topics (calendar-ingested), and the topic
# project carries no such policy today: setting it as a side effect would change
# who may be granted anything in TOPIC_PROJECT — Google's service agents
# included, which later deploy steps grant roles to. Decide it on its own:
#   APPLY_ORG_POLICY=true ./deploy/30_pubsub.sh
if [[ "${APPLY_ORG_POLICY:-false}" == "true" ]]; then
DRS=$(mktemp)
cat > "$DRS" <<EOF
name: projects/${TOPIC_PROJECT}/policies/iam.allowedPolicyMemberDomains
spec:
  rules:
    - values:
        allowedValues:
          - ${WORKSPACE_CUSTOMER_ID}
EOF
if gcloud org-policies set-policy "$DRS" --project="$TOPIC_PROJECT" 2>/dev/null; then
  c_ok "only ${WORKSPACE_DOMAIN} principals can be granted access"
else
  c_warn "could not set domain restricted sharing (needs roles/orgpolicy.policyAdmin)"
  c_warn "99_verify.sh still checks for public bindings, so this is not the only guard"
fi
rm -f "$DRS"
else
  c_warn "skipped (APPLY_ORG_POLICY=true applies it); 99_verify.sh still checks for public bindings"
fi

c_step "topic IAM as configured"
echo "--- $INGESTED_TOPIC ($TOPIC_PROJECT) ---"
gcloud pubsub topics get-iam-policy "$INGESTED_TOPIC" --project="$TOPIC_PROJECT"
echo "--- $CALENDAR_TOPIC ($TOPIC_PROJECT) ---"
gcloud pubsub topics get-iam-policy "$CALENDAR_TOPIC" --project="$TOPIC_PROJECT"
