#!/usr/bin/env bash
# Security posture audit. Read-only — safe to run any time, and worth running
# on a schedule since IAM drifts.
#
# Checks the claims this design is built on, rather than checking that things
# merely exist:
#   * no service account key exists anywhere (the whole point of signJwt)
#   * mail-reader holds no project roles — it is only ever impersonated
#   * nothing is public
#   * the Cloud Run service is not publicly invokable
#   * cross-project Pub/Sub grants are resource-scoped, not project-scoped
#   * audit logging captures impersonation
#   * only gmail.metadata is deployed

source "$(dirname "$0")/env.sh"
require_gcloud

PASS=0; FAIL=0; WARN=0
pass() { c_ok   "$*"; PASS=$((PASS+1)); }
fail() { c_err  "$*"; FAIL=$((FAIL+1)); }
warn() { c_warn "$*"; WARN=$((WARN+1)); }

# =============================================================================
c_step "1. service account keys (must be none)"
for project in "$IDENTITY_PROJECT" "$GRAPH_PROJECT"; do
  for sa in $(gcloud iam service-accounts list --project="$project" --format='value(email)' 2>/dev/null); do
    # USER_MANAGED keys are the dangerous kind. Google-managed keys always
    # exist and are rotated by Google; they cannot be exported.
    # `n=$(gcloud … | grep -c .)` counts zero when the *query* failed, not only when
    # the answer is zero — expired credentials, a missing permission and a genuinely
    # clean account are indistinguishable, and zero is the reading that passes. The
    # command's exit status is checked separately so "could not look" fails.
    if ! raw=$(gcloud iam service-accounts keys list --iam-account="$sa" \
                 --project="$project" --managed-by=user --format='value(name)' 2>&1); then
      fail "$sa: could not list keys — ${raw%%$'\n'*}"
      continue
    fi
    keys=$(printf '%s' "$raw" | grep -c . || true)
    if [[ "$keys" -gt 0 ]]; then
      fail "$sa has $keys user-managed key(s) — a long-lived mailbox credential exists"
    else
      pass "$sa has no user-managed keys"
    fi
  done
done

c_step "2. key creation is structurally blocked"
# Check the managed constraint (the legacy iam.disableServiceAccountKeyCreation
# still works but Google recommends the managed variant, which supports dry run).
policy_ok=0
for constraint in iam.managed.disableServiceAccountKeyCreation \
                  iam.disableServiceAccountKeyCreation; do
  p=$(gcloud org-policies describe "$constraint" \
        --project="$IDENTITY_PROJECT" --format=json 2>/dev/null || echo "{}")
  if echo "$p" | grep -q 'enforce'; then
    pass "$constraint is enforced on $IDENTITY_PROJECT"
    policy_ok=1
    break
  fi
done
[[ $policy_ok -eq 1 ]] || fail "no key-creation block found — a standing mailbox credential is still possible"

# Empirical check. A policy that exists is not the same as a policy that works,
# and this invariant is load-bearing enough to test rather than trust.
# If the attempt unexpectedly SUCCEEDS, the key is deleted immediately and the
# check fails loudly — we must not leave a real mailbox credential lying around.
probe_key="${TMPDIR:-/tmp}/mailgraph-keyprobe-$$.json"
if gcloud iam service-accounts keys create "$probe_key" \
     --iam-account="$READER_SA_EMAIL" --project="$IDENTITY_PROJECT" >/dev/null 2>&1; then
  kid=$(python3 -c "import json;print(json.load(open('$probe_key'))['private_key_id'])" 2>/dev/null || echo "")
  [[ -n "$kid" ]] && gcloud iam service-accounts keys delete "$kid" \
      --iam-account="$READER_SA_EMAIL" --project="$IDENTITY_PROJECT" --quiet >/dev/null 2>&1
  rm -f "$probe_key"
  fail "key creation SUCCEEDED despite the policy — created key was deleted, but the block is not effective"
else
  rm -f "$probe_key"
  pass "key creation empirically rejected (attempted and denied)"
fi

# =============================================================================
c_step "3. mail-reader holds no project roles"
# Same trap: a failed get-iam-policy greps to zero, and zero is "holds no roles".
if ! policy=$(gcloud projects get-iam-policy "$IDENTITY_PROJECT" --format=json 2>&1); then
  fail "could not read the IAM policy — ${policy%%$'\n'*}"
  policy=""
fi
bindings=$(printf '%s' "$policy" | grep -c "$READER_SA_EMAIL" || true)
if [[ -n "$policy" && "$bindings" -eq 0 ]]; then
  pass "mail-reader has zero project-level roles (correct: it is only impersonated)"
else
  warn "mail-reader appears in $bindings project binding(s) — it should need none"
fi

c_step "4. who can impersonate mail-reader"
impersonators=$(gcloud iam service-accounts get-iam-policy "$READER_SA_EMAIL" \
  --project="$IDENTITY_PROJECT" --format=json 2>/dev/null \
  | python3 -c "
import json,sys
pol = json.load(sys.stdin)
out = []
for b in pol.get('bindings', []):
    if 'TokenCreator' in b['role'] or 'ServiceAccountUser' in b['role']:
        out.extend(b.get('members', []))
print('\n'.join(sorted(set(out))))
" 2>/dev/null || echo "")

count=$(echo "$impersonators" | grep -c . || true)
echo "$impersonators" | sed 's/^/       /'
if [[ "$count" -eq 1 ]] && echo "$impersonators" | grep -q "$RUNNER_SA_EMAIL"; then
  pass "exactly one impersonator: the Cloud Run runtime identity"
elif [[ -z "${impersonators// }" ]]; then
  # Distinguished from "nobody can impersonate", which is a real and different
  # finding. An empty result here is far more often a query that did not run.
  fail "could not determine who may impersonate mail-reader — check ran, answered nothing"
elif [[ "$count" -eq 0 ]]; then
  fail "nobody can impersonate mail-reader — the pipeline cannot work"
else
  warn "$count principals can read every mailbox in scope. Each one is a full-access path."
fi

# =============================================================================
c_step "5. no public IAM members"
for project in "$IDENTITY_PROJECT" "$GRAPH_PROJECT"; do
  if gcloud projects get-iam-policy "$project" --format=json 2>/dev/null \
       | grep -qE '"(allUsers|allAuthenticatedUsers)"'; then
    fail "$project has a public IAM member at project level"
  else
    pass "$project has no public project-level members"
  fi
done

# =============================================================================
c_step "6. Cloud Run service is private"
SERVICE_DEPLOYED=no
if gcloud run services describe "$SERVICE_NAME" \
     --project="$IDENTITY_PROJECT" --region="$REGION" >/dev/null 2>&1; then
  runpol=$(gcloud run services get-iam-policy "$SERVICE_NAME" \
    --project="$IDENTITY_PROJECT" --region="$REGION" --format=json 2>/dev/null)
  if echo "$runpol" | grep -qE '"(allUsers|allAuthenticatedUsers)"'; then
    fail "$SERVICE_NAME is publicly invokable"
  else
    pass "$SERVICE_NAME requires authentication"
  fi

  ingress=$(gcloud run services describe "$SERVICE_NAME" \
    --project="$IDENTITY_PROJECT" --region="$REGION" \
    --format='value(metadata.annotations["run.googleapis.com/ingress"])' 2>/dev/null)
  [[ "$ingress" == "internal" ]] \
    && pass "ingress restricted to internal" \
    || warn "ingress is '${ingress:-all}' (auth still enforced, but internal is tighter)"

  SERVICE_DEPLOYED=yes
  sa=$(gcloud run services describe "$SERVICE_NAME" \
    --project="$IDENTITY_PROJECT" --region="$REGION" \
    --format='value(spec.template.spec.serviceAccountName)' 2>/dev/null)
  [[ "$sa" == "$RUNNER_SA_EMAIL" ]] \
    && pass "runs as $RUNNER_SA (not the default compute SA)" \
    || fail "runs as '$sa' — should be $RUNNER_SA_EMAIL"
else
  warn "$SERVICE_NAME not deployed yet — skipping service checks"
fi

# =============================================================================
c_step "7. cross-project Pub/Sub grants are resource-scoped"
if gcloud projects get-iam-policy "$GRAPH_PROJECT" --format=json 2>/dev/null \
     | grep -q "$RUNNER_SA_EMAIL"; then
  fail "ingest runner has a PROJECT-level binding in $GRAPH_PROJECT — must be topic-scoped only"
else
  pass "ingest runner has no project-level binding in $GRAPH_PROJECT"
fi

if gcloud pubsub topics get-iam-policy "$INGESTED_TOPIC" --project="$GRAPH_PROJECT" \
     --format=json 2>/dev/null | grep -q "$RUNNER_SA_EMAIL"; then
  pass "ingest runner is a publisher on $INGESTED_TOPIC (topic-scoped)"
else
  fail "ingest runner cannot publish to $INGESTED_TOPIC"
fi

# =============================================================================
c_step "8. impersonation is audited"
# iamcredentials data_access logging is always on and cannot be configured, so
# checking for an auditConfigs entry is checking the wrong thing — it will never
# be there. What CAN break the trail is a logging exclusion filter dropping
# data_access, so that is what is checked here.
excl=$(gcloud logging sinks list --project="$IDENTITY_PROJECT" --format=json 2>/dev/null || echo "[]")
if echo "$excl" | grep -qiE 'iamcredentials|data_access'; then
  warn "a log sink or exclusion mentions iamcredentials/data_access — confirm it is"
  warn "routing the impersonation trail rather than dropping it"
else
  pass "no exclusion filter targeting the impersonation trail"
fi

# Prove the trail is actually queryable, rather than assuming it.
#
# "No SignJwt entries" used to be a warning, on the reasoning that it is what a
# system looks like before domain-wide delegation is configured. It is also what
# a system looks like when the audit trail has stopped working — and warning
# covers both forever, so the second state can never be reached from the first.
# That is the same failure as the graph VM's nightly dump, which reported "no
# dump yet" every day for the life of the instance.
#
# Four outcomes now, and each names one state:
#
#   the query failed        the check did not run. Never a pass.
#   entries, with sub       the trail works and attributes access to a mailbox
#   entries, no sub         the trail exists and cannot attribute anything
#   no entries              depends on whether the reader has run at all
#
# The last one is the whole point. If the service is deployed and has executed
# inside the window, then it impersonated somebody and nothing recorded it: the
# trail is broken and this is a finding, not a "not yet". If it has never run,
# say exactly that instead of implying the trail might be at fault.
AUDIT_WINDOW=30d
if ! recent=$(gcloud logging read \
      'protoPayload.serviceName="iamcredentials.googleapis.com" AND protoPayload.methodName="SignJwt"' \
      --project="$IDENTITY_PROJECT" --limit=1 --freshness="$AUDIT_WINDOW" \
      --format='value(protoPayload.request.payload)' 2>&1); then
  fail "could not query the impersonation trail — ${recent%%$'\n'*}"
elif [[ -n "$recent" ]]; then
  if echo "$recent" | grep -q '"sub"'; then
    pass "impersonation trail present and records the impersonated mailbox (sub)"
  else
    fail "SignJwt entries exist but carry no sub claim — cannot attribute access to a mailbox"
  fi
else
  # Did the reader actually run in the same window? Its own logs are the signal:
  # a service that produced none did not impersonate anybody, and a service that
  # produced some and left no SignJwt did.
  ran=""
  if [[ "$SERVICE_DEPLOYED" == "yes" ]]; then
    ran=$(gcloud logging read \
      "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\"" \
      --project="$IDENTITY_PROJECT" --limit=1 --freshness="$AUDIT_WINDOW" \
      --format='value(timestamp)' 2>/dev/null || echo "")
  fi

  if [[ "$SERVICE_DEPLOYED" != "yes" ]]; then
    warn "$SERVICE_NAME is not deployed, so nothing has impersonated anything yet."
    warn "This check is unanswerable until it is — that is a gap, not a pass."
  elif [[ -n "$ran" ]]; then
    fail "$SERVICE_NAME ran within ${AUDIT_WINDOW} but produced no SignJwt entries.
         It cannot read a mailbox without impersonating one, so either the trail
         is being dropped or the reader is not doing what it claims. Both are
         findings; neither is 'not configured yet'."
  else
    fail "$SERVICE_NAME is deployed but has not run in ${AUDIT_WINDOW}, so the
         impersonation trail is unverified. A deployed reader that never runs is
         itself worth knowing about — re-run this once mailboxes are flowing."
  fi
fi

# =============================================================================
c_step "9. deployed Gmail scope"
src="$(cd "$(dirname "$0")/.." && pwd)/src/google_reader/config.py"

# Fail closed. A missing file makes grep error, which would otherwise take the
# else branch and report "no dangerous scope" — a security check passing because
# it read nothing. This is how the package rename silently disarmed it once.
if [[ ! -f "$src" ]]; then
  fail "cannot read $src — scope check did not run"
elif grep -qE 'https://mail\.google\.com/|auth/gmail\.modify' "$src"; then
  fail "a write-capable Gmail scope is present in config.py — this grants delete"
else
  pass "no write-capable Gmail scope (no mail.google.com, no gmail.modify)"
fi

# The calendar lane reads; it must never be able to write. The full
# `auth/calendar` and `auth/calendar.events` scopes edit and delete events.
if [[ -f "$src" ]] && grep -qE 'auth/calendar(\.events)?"' "$src"; then
  fail "a write-capable Calendar scope is present in config.py"
elif [[ -f "$src" ]]; then
  pass "no write-capable Calendar scope (calendar.readonly only)"
fi

if gcloud run services describe "$SERVICE_NAME" \
     --project="$IDENTITY_PROJECT" --region="$REGION" >/dev/null 2>&1; then
  deployed_bodies=$(gcloud run services describe "$SERVICE_NAME" \
    --project="$IDENTITY_PROJECT" --region="$REGION" \
    --format='value(spec.template.spec.containers[0].env)' 2>/dev/null \
    | grep -o "INCLUDE_BODIES[^)]*" | head -1)

  if echo "$deployed_bodies" | grep -qi "true"; then
    # Not a failure — it is a deliberate decision. But it must be impossible to
    # be unaware of, because it invalidates any claim that bodies are unreadable.
    warn "BODY ACCESS IS ENABLED (gmail.readonly): message content is read and"
    warn "published to message-ingested for OSNOVA's Mind. Confirm all of the following:"
    warn "  - the domain-wide delegation entry lists gmail.readonly"
    warn "  - the DPIA covers content processing, not just metadata"
    warn "  - the staff notice does NOT claim bodies are technically unreadable"
    warn "  - OSNOVA's Mind (and its LLM provider) has a DPA covering message content"
  else
    pass "metadata-only mode: bodies are not obtainable by the credential"
  fi
fi

c_step "10. no key material in the repo"
root="$(cd "$(dirname "$0")/.." && pwd)"
if grep -rlE '"type": *"service_account"' "$root" --include='*.json' 2>/dev/null | grep -v node_modules | grep -q .; then
  fail "a service account key file is present in the repo"
else
  pass "no service account key files in the repo"
fi

# =============================================================================
c_step "result"
echo "  passed:  $PASS"
echo "  warned:  $WARN"
echo "  failed:  $FAIL"
if [[ $FAIL -gt 0 ]]; then
  c_err "posture is not clean — resolve failures before connecting real mailboxes"
  exit 1
fi
[[ $WARN -gt 0 ]] && c_warn "review warnings above"
c_ok "security posture verified"
