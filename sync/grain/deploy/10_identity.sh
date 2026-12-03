#!/usr/bin/env bash
# The runtime identity, the Grain token, and nothing that reaches another source.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "runtime identity"
gcloud iam service-accounts describe "$READER_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1 \
  || gcloud iam service-accounts create "$READER_SA" \
       --display-name="Grain sync (Cloud Run job)" --project="$PROJECT"
c_ok "$READER_SA_EMAIL"

retry gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/logging.logWriter" \
  --condition=None --quiet >/dev/null
c_ok "logging.logWriter"

c_step "scheduler identity"
# Its own identity, holding one permission: start this job. A scheduler that can
# run anything is a scheduler worth compromising.
gcloud iam service-accounts describe "$SCHEDULER_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1 \
  || gcloud iam service-accounts create "$SCHEDULER_SA" \
       --display-name="Grain sync schedule" --project="$PROJECT"
c_ok "$SCHEDULER_SA_EMAIL"

c_step "secret: ${GRAIN_TOKEN_SECRET_ID}"
if gcloud secrets describe "$GRAIN_TOKEN_SECRET_ID" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud secrets create "$GRAIN_TOKEN_SECRET_ID" --replication-policy=automatic --project="$PROJECT"
  c_ok "created (no version yet)"
fi
# Per secret, per service account — never a project-level role. This binding is
# the whole reason co-locating the syncs is safe: grain-sync in a shared project
# still cannot read `github-token`.
retry gcloud secrets add-iam-policy-binding "$GRAIN_TOKEN_SECRET_ID" --project="$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/secretmanager.secretAccessor" \
  --quiet >/dev/null
c_ok "secretAccessor (secret-scoped)"

# The check that matters most in this project, and it is cheap: a project-level
# accessor role would quietly give this job every other source's credential.
LOOSE=$(gcloud projects get-iam-policy "$PROJECT" --flatten="bindings[].members" \
  --filter="bindings.members:${READER_SA_EMAIL} AND bindings.role:roles/secretmanager" \
  --format='value(bindings.role)' 2>/dev/null | tr '\n' ' ')
[[ -z "$LOOSE" ]] && c_ok "no project-level secret role — per-secret only" \
  || c_err "holds project-level ${LOOSE}— that reaches every other source's token"

if gcloud secrets versions list "$GRAIN_TOKEN_SECRET_ID" --project="$PROJECT" \
     --filter='state:ENABLED' --format='value(name)' 2>/dev/null | grep -q .; then
  c_ok "has an enabled version"
else
  c_warn "NO VERSION — the job cannot authenticate to Grain until you add one."
  echo "      Create a Workspace Access Token (Grain Business; what is deployed"
  echo "      since 2026-11-17) in Grain → Settings → Integrations → API:"
  echo "      https://grain.com/app/settings/integrations?tab=api"
  echo
  echo "      Not a Personal Access Token: its scope is one person's role, and it"
  echo "      lists only what that person can see. If the credential ever loses"
  echo "      reach the run halts rather than announce the corpus deleted, because"
  echo "      a thinner listing is indistinguishable from deletions."
  echo
  echo "      A token that sees more than the last one will meet recordings the"
  echo "      stream has never seen: run the one-off BASELINE_BEFORE execution"
  echo "      (README, \"A one-off baseline\") before they publish as recorded."
  echo
  echo "      Then pipe it in without a trailing newline:"
  echo "      pbpaste | tr -d '\\n' | gcloud secrets versions add ${GRAIN_TOKEN_SECRET_ID} \\"
  echo "        --data-file=- --project=${PROJECT}"
  echo
  echo "      Grain issues no read-only token, so this credential can also retitle a"
  echo "      recording and add tags. This sync never does — two endpoints, both"
  echo "      reads (src/grain_sync/grain.py) — but the credential is wider than the"
  echo "      code, which is the reason it is bound to one secret and one job."
fi

# No Fleet doorbell secret: the doorbell went with Mycelium. The
# `fleet-app-private-key` and `fleet-dispatch-token` secrets in this project, and
# grain-sync's accessor on them, are removed with them.

if [[ -z "$GRAIN_WORKSPACE" ]]; then
  c_err "GRAIN_WORKSPACE is empty — it is part of every uid; refusing to continue"
  exit 1
fi
c_ok "workspace slug: ${GRAIN_WORKSPACE} (part of every uid)"
