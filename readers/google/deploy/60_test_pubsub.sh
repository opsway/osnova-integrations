#!/usr/bin/env bash
# The queue boundary, read back. Read-only: nothing is published, pulled or granted.
#
# Until Mycelium's retirement this script impersonated the graph
# enricher, published a probe and pulled it back from `message-ingested-enricher`.
# That subscription and `graph-enricher@` are gone, and a probe published now
# would be pushed straight to osnova-connector and on to OSNOVA's Mind. So the
# boundary is checked from the IAM policies instead:
#
#   * each topic is published by the ingest runner and nobody else;
#   * each topic is delivered by PUSH only — no pull subscription anyone could
#     drain or read;
#   * nothing is public;
#   * the runner holds no project-level role where the topics live.

source "$(dirname "$0")/env.sh"
require_gcloud

PASS=0
FAIL=0
pass() { c_ok  "PASS  $*"; PASS=$((PASS + 1)); }
fail() { c_err "FAIL  $*"; FAIL=$((FAIL + 1)); }

for topic in "$INGESTED_TOPIC" "$CALENDAR_TOPIC"; do
  c_step "${topic} in ${TOPIC_PROJECT}"
  pubs=$(gcloud pubsub topics get-iam-policy "$topic" --project="$TOPIC_PROJECT" \
    --flatten="bindings[].members" --filter="bindings.role:roles/pubsub.publisher" \
    --format='value(bindings.members)' 2>/dev/null | sort -u | tr '\n' ' ' || echo "?")
  if [[ "$pubs" == "serviceAccount:${RUNNER_SA_EMAIL} " ]]; then
    pass "only ${RUNNER_SA} may publish"
  else
    fail "publishers: ${pubs:-none}; expected ${RUNNER_SA} alone"
  fi

  policy=$(gcloud pubsub topics get-iam-policy "$topic" --project="$TOPIC_PROJECT" \
    --format=json 2>/dev/null || echo "?")
  if [[ "$policy" == "?" ]]; then
    fail "could not read the IAM policy of ${topic}"
  elif grep -qE '"(allUsers|allAuthenticatedUsers)"|"(user|group|domain):' <<<"$policy"; then
    fail "${topic} grants a public, user, group or domain principal"
  else
    pass "${topic} grants only service accounts"
  fi

  subs=$(gcloud pubsub subscriptions list --project="$TOPIC_PROJECT" \
    --filter="topic:projects/${TOPIC_PROJECT}/topics/${topic}" \
    --format='value[separator="|"](name.basename(),pushConfig.pushEndpoint)' 2>/dev/null || echo "?")
  if [[ "$subs" == "?" ]]; then
    fail "could not list subscriptions on ${topic}"
    continue
  fi
  [[ -z "$subs" ]] && fail "${topic} has no subscription — what it publishes is discarded"
  while IFS='|' read -r sub endpoint; do
    [[ -z "$sub" ]] && continue
    if [[ -z "$endpoint" ]]; then
      fail "${sub} is a PULL subscription — anyone granted subscriber on it can read ${topic}"
    else
      pass "${sub} pushes to ${endpoint%%/push*}"
    fi
    spol=$(gcloud pubsub subscriptions get-iam-policy "$sub" --project="$TOPIC_PROJECT" \
      --format=json 2>/dev/null || echo "{}")
    if grep -qE '"(allUsers|allAuthenticatedUsers)"|"(user|group|domain):' <<<"$spol"; then
      fail "${sub} grants a public, user, group or domain principal"
    fi
  done <<<"$subs"
done

c_step "the runner holds no project-level role in ${TOPIC_PROJECT}"
roles=$(gcloud projects get-iam-policy "$TOPIC_PROJECT" --flatten="bindings[].members" \
  --filter="bindings.members:${RUNNER_SA_EMAIL}" --format='value(bindings.role)' 2>/dev/null \
  | tr '\n' ' ')
[[ -z "$roles" ]] && pass "topic-scoped only" || fail "project-level ${roles}"

c_step "gmail-changes in ${IDENTITY_PROJECT}"
policy=$(gcloud pubsub topics get-iam-policy "$GMAIL_TOPIC" --project="$IDENTITY_PROJECT" \
  --format=json 2>/dev/null || echo "{}")
if grep -qE '"(allUsers|allAuthenticatedUsers)"' <<<"$policy"; then
  fail "${GMAIL_TOPIC} has a public IAM member"
else
  pass "${GMAIL_TOPIC} has no public members"
fi

c_step "result"
echo "  passed: $PASS"
echo "  failed: $FAIL"
if [[ $FAIL -gt 0 ]]; then
  c_err "queue boundary is NOT correct"
  exit 1
fi
c_ok "queue boundary verified: one publisher, push-only delivery, nothing public"
