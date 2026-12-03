#!/usr/bin/env bash
# The runtime identity, the scheduler's, and the ORC token's secret (no value: you add it).
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "runtime identity"
gcloud iam service-accounts describe "$READER_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1 \
  || gcloud iam service-accounts create "$READER_SA" \
       --display-name="ORC reader (Cloud Run job)" --project="$PROJECT"
c_ok "$READER_SA_EMAIL"
retry gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/logging.logWriter" \
  --condition=None --quiet >/dev/null
c_ok "logging.logWriter"

c_step "scheduler identity"
# Its own identity, holding one permission (40_deploy.sh): start this job.
gcloud iam service-accounts describe "$SCHEDULER_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1 \
  || gcloud iam service-accounts create "$SCHEDULER_SA" \
       --display-name="ORC reader schedule" --project="$PROJECT"
c_ok "$SCHEDULER_SA_EMAIL"

c_step "secret: ${ORC_TOKEN_SECRET_ID}"
if gcloud secrets describe "$ORC_TOKEN_SECRET_ID" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud secrets create "$ORC_TOKEN_SECRET_ID" --replication-policy=automatic --project="$PROJECT"
  c_ok "created (no version yet)"
fi
# Per secret, per service account — never a project-level role.
retry gcloud secrets add-iam-policy-binding "$ORC_TOKEN_SECRET_ID" --project="$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/secretmanager.secretAccessor" \
  --quiet >/dev/null
c_ok "secretAccessor (secret-scoped)"

LOOSE=$(gcloud projects get-iam-policy "$PROJECT" --flatten="bindings[].members" \
  --filter="bindings.members:${READER_SA_EMAIL} AND bindings.role:roles/secretmanager" \
  --format='value(bindings.role)' 2>/dev/null | tr '\n' ' ')
[[ -z "$LOOSE" ]] && c_ok "no project-level secret role — per-secret only" \
  || c_err "holds project-level ${LOOSE}— that reaches every other source's token"

if gcloud secrets versions list "$ORC_TOKEN_SECRET_ID" --project="$PROJECT" \
     --filter='state:ENABLED' --format='value(name)' 2>/dev/null | grep -q .; then
  c_ok "has an enabled version"
else
  c_warn "NO VERSION — the job cannot read ORC until you add one."
  echo "      A personal access token of a PLATFORM ADMIN (admin on platform:root) in ORC:"
  echo "      the AI usage report crosses every tenant and refuses anyone else. It is the"
  echo "      widest credential ORC issues and this job only GETs one route with it"
  echo "      (src/orc_reader/orc.py). Set an expiry when minting it: ORC's default is none."
  echo
  echo "      Then pipe it in without a trailing newline:"
  echo "      pbpaste | tr -d '\\n' | gcloud secrets versions add ${ORC_TOKEN_SECRET_ID} \\"
  echo "        --data-file=- --project=${PROJECT}"
fi
