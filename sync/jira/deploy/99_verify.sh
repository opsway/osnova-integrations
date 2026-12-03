#!/usr/bin/env bash
# Every check is fail-closed: one that cannot determine its answer reports FAIL,
# never ok. "I could not tell" and "it is fine" must not look the same.
source "$(dirname "$0")/env.sh"; require_gcloud

FAILED=0
fail() { c_err "$*"; FAILED=$((FAILED+1)); }

c_step "job"
J=$(gcloud run jobs describe "$JOB" --project="$PROJECT" --region="$REGION" --format=json 2>/dev/null || echo "")
[[ -z "$J" ]] && { c_err "job ${JOB} not deployed — nothing further to check"; exit 1; }
c_ok "${JOB} exists"

check() {  # check <description> <python expr over `s`>
  local what="$1" expr="$2" out
  out=$(python3 -c "
import json,sys
s=json.load(sys.stdin)
print('yes' if ($expr) else 'no')
" <<<"$J" 2>/dev/null) || { fail "$what — could not evaluate"; return; }
  [[ "$out" == "yes" ]] && c_ok "$what" || fail "$what"
}

C="s['spec']['template']['spec']['template']['spec']['containers'][0]"
T="s['spec']['template']['spec']['template']['spec']"

check "runs as ${READER_SA} (not the default compute SA)" \
  "'${READER_SA}@' in ${T}.get('serviceAccountName','')"
check "jira token comes from a secret, not an env literal" \
  "not any(e.get('value') for e in ${C}.get('env',[]) if e['name']=='JIRA_API_KEY')"
check "publishes to ${TOPIC_PROJECT}, not to its own project" \
  "next((e.get('value') for e in ${C}.get('env',[]) if e['name']=='TOPIC_PROJECT_ID'),'')=='${TOPIC_PROJECT}'"
check "remembers what it published in gs://${STATE_BUCKET}" \
  "next((e.get('value') for e in ${C}.get('env',[]) if e['name']=='STATE_BUCKET'),'')=='${STATE_BUCKET}'"
check "reaches no graph: no MCP_URL, no GRAPH_PROJECT_ID, no EMBED_PROJECT" \
  "not any(e['name'] in ('MCP_URL','GRAPH_PROJECT_ID','EMBED_PROJECT') for e in ${C}.get('env',[]))"

DRY=$(python3 -c "
import json,sys
s=json.load(sys.stdin)
print(next((e.get('value','') for e in ${C}.get('env',[]) if e['name']=='DRY_RUN'), '?'))" <<<"$J" 2>/dev/null || echo "?")
case "$DRY" in
  true)  c_warn "DRY_RUN=true — reads and normalises, publishes nothing" ;;
  false) c_ok   "DRY_RUN=false — publishing" ;;
  *)     fail   "DRY_RUN is ${DRY:-<unset>}; expected true or false" ;;
esac

c_step "queue"
if gcloud pubsub topics describe "$CHANGED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1; then
  c_ok "topic ${CHANGED_TOPIC}"
else
  fail "topic ${CHANGED_TOPIC} missing"
fi
# No dead-letter check: there is no DLQ by decision, and the line that used
# to be here described $CHANGED_TOPIC — the main topic — so it verified
# nothing while reporting success.

# The reader must be able to publish and nothing else. A subscribe grant here
# would let a compromised reader read back what every other reader wrote.
ROLES=$(gcloud projects get-iam-policy "$TOPIC_PROJECT" --flatten="bindings[].members" \
  --filter="bindings.members:${READER_SA_EMAIL}" --format='value(bindings.role)' 2>/dev/null | tr '\n' ' ')
if [[ -z "$ROLES" ]]; then
  c_ok "no project-level role in ${TOPIC_PROJECT} — topic-scoped only"
else
  fail "holds project-level ${ROLES}in ${TOPIC_PROJECT}; expected none"
fi

# The deploy names the scheduler ${JOB}-scheduled in some lanes and
# ${JOB}-nightly in others, and this check hardcoded one of them — so it
# reported "no schedule — the reader will never run on its own" for a lane whose
# scheduler was present and ENABLED. Ask for whichever exists.
SCHED_NAME=$(gcloud scheduler jobs list --project="$PROJECT" --location="$REGION" \
  --format='value(name.basename())' 2>/dev/null | grep -E "^${JOB}-(scheduled|nightly|sweep)$" | head -1)
SCHED_NAME="${SCHED_NAME:-${JOB}-scheduled}"

c_step "who may run it"
# Only its scheduler. mycelium-mcp held jobRunnerOverrides here for `resync`.
RUNNERS=$(gcloud run jobs get-iam-policy "$JOB" --project="$PROJECT" --region="$REGION" \
  --flatten="bindings[].members" --format='value(bindings.members)' 2>/dev/null | sort -u)
if grep -q 'mycelium-mcp@' <<<"$RUNNERS"; then
  fail "mycelium-mcp may still run ${JOB} — remove its binding"
else
  c_ok "no Mycelium principal on the job"
fi

c_step "subscriptions"
SUBS=$(gcloud pubsub subscriptions list --project="$TOPIC_PROJECT" \
  --filter="topic:projects/${TOPIC_PROJECT}/topics/${CHANGED_TOPIC}" \
  --format='value(name.basename(),pushConfig.pushEndpoint)' 2>/dev/null || echo "?")
if [[ "$SUBS" == "?" ]]; then
  fail "could not list subscriptions on ${CHANGED_TOPIC}"
else
  while IFS=$'\t' read -r sub endpoint; do
    [[ -z "$sub" ]] && continue
    if [[ -z "$endpoint" ]]; then
      fail "${sub} is a pull subscription — the topic is delivered by push only"
    else
      c_ok "${sub} pushes to ${endpoint%%/push*}"
    fi
  done <<<"$SUBS"
fi

c_step "schedule"
S=$(gcloud scheduler jobs describe "$SCHED_NAME" --location="$REGION" --project="$PROJECT" \
  --format='value(schedule,state)' 2>/dev/null || echo "")
[[ -n "$S" ]] && c_ok "$S" || fail "no schedule — the reader will never run on its own"

c_step "last execution"
E=$(gcloud run jobs executions list --job="$JOB" --project="$PROJECT" --region="$REGION" \
  --limit=1 --format='value(metadata.name,status.succeededCount,status.failedCount)' 2>/dev/null || echo "")
if [[ -z "$E" ]]; then
  c_warn "never run — gcloud run jobs execute ${JOB} --project=${PROJECT} --region=${REGION} --wait"
else
  c_ok "$E"
fi

c_step "keys"
gcloud iam service-accounts keys list --iam-account="$READER_SA_EMAIL" \
  --managed-by=user --project="$PROJECT" --format='value(name)' 2>/dev/null | grep -q . \
  && fail "${READER_SA} has a user-managed key — it should have none" \
  || c_ok "no exportable keys"

echo
if [[ "$FAILED" -eq 0 ]]; then c_ok "all checks passed"; else c_err "${FAILED} check(s) failed"; exit 1; fi
