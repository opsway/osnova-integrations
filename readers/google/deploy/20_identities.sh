#!/usr/bin/env bash
# Service accounts and least-privilege IAM.
#
# The separation that matters:
#
#   mail-reader@       holds mailbox access. Has NO project roles at all and no
#                      keys. It cannot log in, cannot be used directly, and only
#                      exists to be impersonated.
#   mailgraph-runner@  what Cloud Run runs as. Can mint tokens for mail-reader
#                      and publish to its two topics, and nothing else there.
#
# The topics are delivered by push to osnova-connector, which holds no Gmail
# access. `graph-enricher@`, the graph side that used to pull them, is gone with
# Mycelium.

source "$(dirname "$0")/env.sh"
require_gcloud

mk_sa() {
  local name="$1" project="$2" desc="$3"
  if gcloud iam service-accounts describe \
       "${name}@${project}.iam.gserviceaccount.com" --project="$project" >/dev/null 2>&1; then
    c_ok "service account $name exists"
  else
    gcloud iam service-accounts create "$name" \
      --project="$project" --display-name="$name" --description="$desc"
    c_ok "created service account $name"
  fi
}

c_step "service accounts"
mk_sa "$READER_SA"    "$IDENTITY_PROJECT" "Impersonates Workspace mailboxes. Never holds a key."
mk_sa "$RUNNER_SA"    "$IDENTITY_PROJECT" "Cloud Run runtime identity for mailgraph-ingest."
mk_sa "$PUSHER_SA"    "$IDENTITY_PROJECT" "Mints OIDC tokens for Pub/Sub push to Cloud Run."
mk_sa "$SCHEDULER_SA" "$IDENTITY_PROJECT" "Cloud Scheduler identity for cron endpoints."

# --- the one binding that grants mailbox access ------------------------------
c_step "impersonation chain: runner -> reader"
gcloud iam service-accounts add-iam-policy-binding "$READER_SA_EMAIL" \
  --project="$IDENTITY_PROJECT" \
  --member="serviceAccount:${RUNNER_SA_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator" \
  --condition=None >/dev/null
c_ok "runner may signJwt as reader (this single binding is what grants mailbox access)"

# --- runner: state + telemetry only -----------------------------------------
c_step "runner roles in $IDENTITY_PROJECT"
for role in roles/datastore.user roles/logging.logWriter roles/monitoring.metricWriter; do
  gcloud projects add-iam-policy-binding "$IDENTITY_PROJECT" \
    --member="serviceAccount:${RUNNER_SA_EMAIL}" \
    --role="$role" --condition=None >/dev/null
  c_ok "runner: $role"
done

# --- runner: Vertex, in whichever project pays for it -----------------------
# This is a grant OUTSIDE the identity project, which is worth naming:
# the runner can now call one API in one other project. It is outbound-only —
# aiplatform.user cannot read a model, a dataset or a bucket back — and Vertex
# is not iamcredentials, so the "who read whose mailbox, when" trail that
# and depend on is unaffected.
#
# Skipped rather than failed when EMBED_PROJECT is empty: a deployment that does
# not embed should not need a cross-project binding to install.
c_step "runner: Vertex access"
if [[ -n "${EMBED_PROJECT:-}" ]]; then
  gcloud projects add-iam-policy-binding "$EMBED_PROJECT" \
    --member="serviceAccount:${RUNNER_SA_EMAIL}" \
    --role="roles/aiplatform.user" --condition=None >/dev/null
  c_ok "runner: roles/aiplatform.user in $EMBED_PROJECT"
else
  c_warn "EMBED_PROJECT unset — no Vertex grant; records will publish without vectors"
fi

# --- block service account keys ---------------------------------------------
# Google: "Using service account keys is not necessary to perform domain-wide
# delegation. Use the signJwt API instead." This makes that structural — a key
# cannot be created even by accident or by a future well-meaning engineer.
c_step "org policy: disable service account key creation"
# The managed constraint, which supports dry run and simulation. 99_verify.sh also accepts the
# legacy constraints/iam.disableServiceAccountKeyCreation.
POLICY_FILE=$(mktemp)
cat > "$POLICY_FILE" <<EOF
name: projects/${IDENTITY_PROJECT}/policies/iam.managed.disableServiceAccountKeyCreation
spec:
  rules:
    - enforce: true
EOF
if gcloud org-policies set-policy "$POLICY_FILE" \
     --project="$IDENTITY_PROJECT" --quiet 2>/dev/null; then
  c_ok "service account key creation is blocked on $IDENTITY_PROJECT"
else
  c_warn "could not set the key-creation policy — needs roles/orgpolicy.policyAdmin."
  c_warn "Organization Admin alone does NOT include orgpolicy.policies.create."
  c_warn "Grant it, then re-run:"
  c_warn "  gcloud organizations add-iam-policy-binding ${ORG_ID} \\"
  c_warn "    --member=user:\$(gcloud config get-value account) \\"
  c_warn "    --role=roles/orgpolicy.policyAdmin"
  c_warn "Set this before go-live: it is the structural guarantee that no"
  c_warn "long-lived mailbox credential can ever exist."
fi
rm -f "$POLICY_FILE"

# --- audit logging for impersonation ----------------------------------------
# Nothing to configure here, and that is worth knowing rather than guessing:
# iamcredentials.googleapis.com does NOT support service-level audit config
# (attempting it returns "does not support service level configuration").
# Its data_access logs are always on and cannot be disabled.
#
# Verified empirically: a SignJwt entry carries the caller, the target service
# account, AND the full JWT claim set in protoPayload.request.payload —
# including "sub", the impersonated mailbox, and the requested scope. That is
# the complete "who read whose mailbox, when" trail, for free.
#
# The only realistic way to lose it is a logging exclusion filter, so that is
# what 99_verify.sh checks.
c_step "audit logging for IAM Credentials"
c_ok "always-on and not configurable — data_access logs capture caller + sub + scope"
exclusions=$(gcloud logging settings describe --project="$IDENTITY_PROJECT" \
  --format='value(disableDefaultSink)' 2>/dev/null || echo "")
if [[ "$exclusions" == "True" ]]; then
  c_warn "the default log sink is disabled on this project — the impersonation"
  c_warn "trail may not be retained. Confirm a sink captures data_access logs."
else
  c_ok "default log sink active"
fi

c_step "summary"
echo "  reader   : $READER_SA_EMAIL"
echo "             (0 project roles, 0 keys — only impersonated)"
echo "  runner   : $RUNNER_SA_EMAIL"
echo "             tokenCreator on reader + firestore + logs"
echo "             (no Gmail access, no tokenCreator)"
