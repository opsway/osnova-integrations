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
check "grain token comes from a secret, not an env literal" \
  "not any(e.get('value') for e in ${C}.get('env',[]) if e['name']=='GRAIN_TOKEN')"
check "publishes to ${TOPIC_PROJECT}, not to its own project" \
  "next((e.get('value') for e in ${C}.get('env',[]) if e['name']=='TOPIC_PROJECT_ID'),'')=='${TOPIC_PROJECT}'"
check "reaches no graph and rings no Fleet doorbell" \
  "not any(e['name'] in ('MCP_URL','GRAPH_PROJECT_ID','CHANGED_TOPIC','FLEET_WORKFLOWS','FLEET_APP_PRIVATE_KEY') for e in ${C}.get('env',[]))"
check "workspace slug is set (it is part of every uid)" \
  "next((e.get('value') for e in ${C}.get('env',[]) if e['name']=='GRAIN_WORKSPACE'),'')!=''"
check "api version is pinned" \
  "next((e.get('value') for e in ${C}.get('env',[]) if e['name']=='GRAIN_API_VERSION'),'')!=''"

DRY=$(python3 -c "
import json,sys
s=json.load(sys.stdin)
print(next((e.get('value','') for e in ${C}.get('env',[]) if e['name']=='DRY_RUN'), '?'))" <<<"$J" 2>/dev/null || echo "?")
case "$DRY" in
  true)  c_warn "DRY_RUN=true — reads and normalises, publishes nothing" ;;
  false) c_ok   "DRY_RUN=false — publishing" ;;
  *)     fail   "DRY_RUN is ${DRY:-<unset>}; expected true or false" ;;
esac

env_of() {  # env_of <NAME> — the job's value for one variable, or ""
  python3 -c "
import json,sys
s=json.load(sys.stdin)
print(next((e.get('value','') for e in ${C}.get('env',[]) if e['name']=='$1'), ''))" <<<"$J" 2>/dev/null || echo ""
}

# Both are the settings' decisions: the job must hold exactly what the settings say.
SKIP_SET=$(env_of SKIP_RESTRICTED)
if [[ "$SKIP_SET" != "$SKIP_RESTRICTED" ]]; then
  fail "SKIP_RESTRICTED is '${SKIP_SET}' on the job, '${SKIP_RESTRICTED}' in the settings — redeploy"
elif [[ "$SKIP_SET" == "false" ]]; then
  c_ok "SKIP_RESTRICTED=false, as the settings say — restricted recordings reach Mind too"
else
  c_ok "SKIP_RESTRICTED=${SKIP_SET}, as the settings say"
fi
SINCE_SET=$(env_of SINCE)
BASELINE_SET=$(env_of BASELINE_BEFORE)
if [[ "$BASELINE_SET" != "$BASELINE_BEFORE" ]]; then
  fail "BASELINE_BEFORE is '${BASELINE_SET}' on the job, '${BASELINE_BEFORE}' in the settings —"
  c_warn "a never-seen recording that started before the job's value is remembered silently."
  c_warn "Redeploy with 40_deploy.sh, which sets the settings' value."
elif [[ -n "$BASELINE_SET" ]]; then
  c_ok "BASELINE_BEFORE=${BASELINE_SET}, as the settings say — a never-seen recording that"
  c_ok "started before it is remembered silently, never announced as recorded"
else
  c_ok "no BASELINE_BEFORE on the job, as the settings say"
fi
LOOKBACK=$(env_of LOOKBACK_DAYS)
if [[ -n "$SINCE_SET" ]]; then
  c_warn "SINCE=${SINCE_SET} pinned on the job — every hourly run is bounded there,"
  c_warn "and the sweep's override does not clear it. Deliberate one-off?"
elif [[ -z "$LOOKBACK" ]]; then
  fail "LOOKBACK_DAYS is unset — the job would list every recording every hour"
elif [[ "$LOOKBACK" == "0" ]]; then
  c_warn "LOOKBACK_DAYS=0 on the job — every hourly run lists the whole history"
  c_warn "(hundreds of requests against a 300/minute workspace budget). Intended?"
else
  c_ok "hourly runs look back ${LOOKBACK} days; the nightly sweep lists everything"
fi

c_step "queue"
if gcloud pubsub topics describe grain-changed --project="$TOPIC_PROJECT" >/dev/null 2>&1; then
  c_warn "topic grain-changed still exists — the graph-era stream; delete it"
else
  c_ok "no grain-changed topic"
fi

# The reader must be able to publish and nothing else. A subscribe grant here
# would let a compromised reader read back what every other reader wrote.
ROLES=$(gcloud projects get-iam-policy "$TOPIC_PROJECT" --flatten="bindings[].members" \
  --filter="bindings.members:${READER_SA_EMAIL}" --format='value(bindings.role)' 2>/dev/null | tr '\n' ' ')
if [[ -z "$ROLES" ]]; then
  c_ok "no project-level role in ${TOPIC_PROJECT} — topic-scoped only"
else
  fail "holds project-level ${ROLES}in ${TOPIC_PROJECT}; expected none"
fi

c_step "grain-ingested stream"
STREAM_TOPIC_SET=$(python3 -c "
import json,sys
s=json.load(sys.stdin)
c=s['spec']['template']['spec']['template']['spec']['containers'][0]
print(next((e.get('value') or '' for e in c.get('env',[]) if e['name']=='INGESTED_TOPIC'),''))
" <<<"$J" 2>/dev/null || echo "?")
if [[ "$STREAM_TOPIC_SET" == "?" ]]; then
  fail "could not read INGESTED_TOPIC from the job"
elif [[ -z "$STREAM_TOPIC_SET" ]]; then
  fail "INGESTED_TOPIC is empty — the stream is all this job does"
else
  c_ok "stream on: ${STREAM_TOPIC_SET}"
  gcloud pubsub subscriptions describe "$INGESTED_SUB" --project="$TOPIC_PROJECT" >/dev/null 2>&1 \
    && c_ok "subscription ${INGESTED_SUB}" \
    || fail "subscription ${INGESTED_SUB} missing — every stream record is discarded on arrival"
  gcloud firestore databases describe --database="$STREAM_DATABASE" --project="$PROJECT" --quiet >/dev/null 2>&1 \
    && c_ok "state database ${STREAM_DATABASE}" \
    || fail "state database ${STREAM_DATABASE} missing — every run will fail"
  # Exactly one publisher on the topic: this job.
  PUBS=$(gcloud pubsub topics get-iam-policy "$STREAM_TOPIC_SET" --project="$TOPIC_PROJECT" \
    --flatten="bindings[].members" --filter="bindings.role:roles/pubsub.publisher" \
    --format='value(bindings.members)' 2>/dev/null | tr '\n' ' ')
  [[ "$PUBS" == "serviceAccount:${READER_SA_EMAIL} " ]] \
    && c_ok "only ${READER_SA} may publish to ${STREAM_TOPIC_SET}" \
    || fail "publishers on ${STREAM_TOPIC_SET}: ${PUBS:-none}; expected ${READER_SA} alone"
fi

c_step "secrets"
# The check that makes co-locating the syncs safe. A project-level accessor role
# would hand this job every other source's credential.
LOOSE=$(gcloud projects get-iam-policy "$PROJECT" --flatten="bindings[].members" \
  --filter="bindings.members:${READER_SA_EMAIL} AND bindings.role:roles/secretmanager" \
  --format='value(bindings.role)' 2>/dev/null | tr '\n' ' ')
[[ -z "$LOOSE" ]] && c_ok "no project-level secret role — per-secret only" \
  || fail "holds project-level ${LOOSE}— that reaches every other source's token"

if gcloud secrets get-iam-policy "$GRAIN_TOKEN_SECRET_ID" --project="$PROJECT" \
     --format='value(bindings.members)' 2>/dev/null | grep -q "$READER_SA_EMAIL"; then
  c_ok "${READER_SA} may read ${GRAIN_TOKEN_SECRET_ID} (secret-scoped)"
else
  fail "${READER_SA} cannot read ${GRAIN_TOKEN_SECRET_ID}"
fi

c_step "schedule"
S=$(gcloud scheduler jobs describe "${JOB}-scheduled" --location="$REGION" --project="$PROJECT" \
  --format='value(schedule,state)' 2>/dev/null || echo "")
[[ -n "$S" ]] && c_ok "hourly: $S" || fail "no schedule — the reader will never run on its own"

# The sweep is not a nicety: without it every run is windowed, a windowed run
# announces no deletion, and an unseeded stream never seeds.
W=$(gcloud scheduler jobs describe "${JOB}-sweep" --location="$REGION" --project="$PROJECT" \
  --format='value(schedule,state)' 2>/dev/null || echo "")
if [[ -z "$W" ]]; then
  fail "no ${JOB}-sweep — nothing would ever list the full history, so no deletion"
  fail "would ever be noticed. Re-run 40_deploy.sh"
else
  c_ok "sweep: $W"
  # Whether it can actually fire. Running a job with an override needs
  # `run.jobs.runWithOverrides`, which `roles/run.invoker` does not carry, and
  # the failure is a bare `status.code: 7` on the scheduler with no execution and
  # no log line — indistinguishable from a sweep that ran and found nothing.
  #
  # Two fields, and both are needed. `status.code` holds the last *error*, so it
  # is empty after a success — but it reads `-1` with **no `lastAttemptTime`** on
  # a job that has not fired since it was last edited, and every `40_deploy.sh`
  # edits it. Treating that sentinel as a failure made this check cry wolf on
  # every deploy, which is how a check stops being read.
  # The separator is `|` deliberately, and it is load-bearing. gcloud's default is
  # a tab, an empty `status.code` puts that separator *first*, and `read` discards
  # leading IFS **whitespace** whatever IFS is set to — so the timestamp slid into
  # $LAST and a healthy sweep reported "failed with status 2026-08-21T20:46:06Z".
  # A non-whitespace separator keeps the empty field.
  IFS='|' read -r LAST WHEN < <(gcloud scheduler jobs describe "${JOB}-sweep" \
    --location="$REGION" --project="$PROJECT" \
    --format='value[separator="|"](status.code,lastAttemptTime)' 2>/dev/null \
    || printf '?|?')
  case "$LAST" in
    "")   c_ok "last sweep attempt: no error${WHEN:+ (${WHEN})}" ;;
    7)    fail "the last sweep attempt was PERMISSION_DENIED — the scheduler cannot"
          fail "run this job with an override. Re-run 40_deploy.sh to grant it." ;;
    "?")  c_warn "could not read the sweep's last attempt status" ;;
    -*)   if [[ -z "$WHEN" ]]; then
            # Never fired since the last edit. Not evidence of health, so say so
            # rather than print a green line: the permission failure this check
            # exists for would look identical until the next 03:20.
            c_warn "the sweep has not fired since it was last deployed — its next"
            c_warn "run is the first evidence it still can. Force one now with:"
            c_warn "  gcloud scheduler jobs run ${JOB}-sweep --location=$REGION --project=$PROJECT"
          else
            fail "the last sweep attempt failed with status ${LAST} at ${WHEN}"
          fi ;;
    *)    fail "the last sweep attempt failed with status ${LAST}${WHEN:+ at ${WHEN}}" ;;
  esac
  B=$(gcloud scheduler jobs describe "${JOB}-sweep" --location="$REGION" --project="$PROJECT" \
    --format='value(httpTarget.body)' 2>/dev/null | base64 --decode 2>/dev/null || echo "")
  case "$B" in
    *LOOKBACK_DAYS*\"0\"*|*LOOKBACK_DAYS*0*) c_ok "sweep overrides LOOKBACK_DAYS=0 (full listing)" ;;
    *) fail "the sweep does not override LOOKBACK_DAYS — it would run windowed and tombstone nothing" ;;
  esac
fi

c_step "who may run it"
# Only its scheduler. mycelium-mcp held run.invoker and jobRunnerOverrides here
# for `resync`, which went with the MCP.
RUNNERS=$(gcloud run jobs get-iam-policy "$JOB" --project="$PROJECT" --region="$REGION" \
  --flatten="bindings[].members" --format='value(bindings.members)' 2>/dev/null | sort -u)
if grep -q 'mycelium-mcp@' <<<"$RUNNERS"; then
  fail "mycelium-mcp may still run ${JOB} — remove its bindings"
else
  c_ok "no Mycelium principal on the job"
fi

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
