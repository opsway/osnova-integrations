#!/usr/bin/env bash
# Security posture audit. Read-only, safe to run any time.
# Checks the claims the design rests on, not merely that things exist.

source "$(dirname "$0")/env.sh"
require_gcloud

PASS=0; FAIL=0; WARN=0
pass() { c_ok   "$*"; PASS=$((PASS+1)); }
fail() { c_err  "$*"; FAIL=$((FAIL+1)); }
warn() { c_warn "$*"; WARN=$((WARN+1)); }

URL=$(cat "$(dirname "$0")/.service_url" 2>/dev/null || echo "")

c_step "1. unsigned deliveries are refused"
if [[ -z "$URL" ]]; then
  warn "service not deployed yet (no deploy/.service_url)"
else
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${URL}/github/events" \
    -H 'X-GitHub-Event: push' -d '{}' || echo "000")
  [[ "$code" == "401" ]] && pass "unsigned POST is refused (401)" \
    || fail "unsigned POST to /github/events returned $code, expected 401"
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${URL}/github/events" \
    -H 'X-GitHub-Event: push' -H 'X-Hub-Signature-256: sha256=00' -d '{}' || echo "000")
  [[ "$code" == "401" ]] && pass "wrongly signed POST is refused (401)" \
    || fail "wrongly signed POST returned $code, expected 401"
fi

c_step "2. publish is topic-scoped"
# Read into a variable first: `gcloud … | grep -q` under pipefail can fail on SIGPIPE
# exactly when grep matches, and report the binding it found as absent.
if ! policy=$(gcloud projects get-iam-policy "$TOPIC_PROJECT" --format=json 2>/dev/null); then
  fail "can't read $TOPIC_PROJECT's IAM policy"
elif grep -q "$READER_SA_EMAIL" <<< "$policy"; then
  fail "reader has a PROJECT-level binding in $TOPIC_PROJECT: must be topic-scoped"
else
  pass "reader has no project-level binding in $TOPIC_PROJECT"
fi
publishers=$(gcloud pubsub topics get-iam-policy "$EVENTS_TOPIC" --project="$TOPIC_PROJECT" \
  --flatten='bindings[].members' --filter='bindings.role=roles/pubsub.publisher' \
  --format='value(bindings.members)' 2>/dev/null || true)
[[ "$publishers" == "serviceAccount:${READER_SA_EMAIL}" ]] \
  && pass "$EVENTS_TOPIC's only publisher is the reader" \
  || fail "$EVENTS_TOPIC publishers: ${publishers:-none}"

c_step "3. the topic is delivered by push only, to the connector"
subs=$(gcloud pubsub subscriptions list --project="$TOPIC_PROJECT" \
  --filter="topic:projects/${TOPIC_PROJECT}/topics/${EVENTS_TOPIC}" \
  --format='value(name.basename(),pushConfig.pushEndpoint)' 2>/dev/null || true)
if [[ -z "$subs" ]]; then
  warn "no subscription yet: run connectors/osnova/deploy/50_subscriptions.sh"
else
  while read -r name endpoint; do
    [[ "$endpoint" == */push/github ]] && pass "$name pushes to the connector" \
      || fail "$name is not a push to the connector (${endpoint:-pull})"
  done <<< "$subs"
fi

c_step "4. both secrets have a version"
for sid in "$WEBHOOK_SECRET_ID" "$PRIVATE_KEY_ID"; do
  versions=$(gcloud secrets versions list "$sid" --project="$PROJECT" --filter='state=ENABLED' \
    --format='value(name)' 2>/dev/null || true)
  n=$(grep -c . <<< "$versions" || true)
  [[ "$n" -gt 0 ]] && pass "$sid has an enabled version" || fail "$sid has no enabled version"
done

c_step "summary"
echo "  pass: $PASS   warn: $WARN   fail: $FAIL"
[[ "$FAIL" -eq 0 ]]
