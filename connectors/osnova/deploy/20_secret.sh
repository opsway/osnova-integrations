#!/usr/bin/env bash
# The deployment's Mind token (one per Mind deployment, no organization in it), in Secret
# Manager. The secret is created here; its value is added by a person, from a file, never typed
# into a shell's history or printed:
#
#   gcloud secrets versions add "$TOKEN_SECRET" --project="$PROJECT" --data-file=<token file>
#
# (The OSNOVA operator writes that file: 0600, the token never printed.)
#
# Only the runner may read it.
#
# Each support client's Mind token is a secret of its own, named in
# SUPPORT_INSTANCES (env.sh), made and bound here the same way; its value is that client's
# organization's Mind token, issued by OSNOVA's operator and added from a file the same way:
#
#   gcloud secrets versions add <client secret> --project="$PROJECT" --data-file=<token file>

source "$(dirname "$0")/env.sh"
require_gcloud

c_step "secret $TOKEN_SECRET"
if gcloud secrets describe "$TOKEN_SECRET" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud secrets create "$TOKEN_SECRET" --project="$PROJECT" --replication-policy=user-managed --locations="$REGION"
  c_ok "created (empty: add its version as above)"
fi
gcloud secrets add-iam-policy-binding "$TOKEN_SECRET" --project="$PROJECT" \
  --member="serviceAccount:${RUNNER_SA_EMAIL}" --role="roles/secretmanager.secretAccessor" >/dev/null
c_ok "$RUNNER_SA may read it"
if gcloud secrets versions list "$TOKEN_SECRET" --project="$PROJECT" --filter='state=ENABLED' --format='value(name)' | grep -q .; then
  c_ok "a version is set"
else
  c_err "no version yet: add it (above) before 40_deploy.sh"
fi

# One secret per support client; only the runner may read each.
while read -r key secret _; do
  c_step "secret $secret (support client $key)"
  if gcloud secrets describe "$secret" --project="$PROJECT" >/dev/null 2>&1; then
    c_ok "exists"
  else
    gcloud secrets create "$secret" --project="$PROJECT" --replication-policy=user-managed --locations="$REGION"
    c_ok "created (empty: add its version as above)"
  fi
  gcloud secrets add-iam-policy-binding "$secret" --project="$PROJECT" \
    --member="serviceAccount:${RUNNER_SA_EMAIL}" --role="roles/secretmanager.secretAccessor" >/dev/null
  c_ok "$RUNNER_SA may read it"
  if gcloud secrets versions list "$secret" --project="$PROJECT" --filter='state=ENABLED' --format='value(name)' | grep -q .; then
    c_ok "a version is set"
  else
    c_err "no version yet: add $key's Mind token (above) before 40_deploy.sh"
  fi
done < <(support_clients)
