#!/usr/bin/env bash
# The runtime identity, the Odoo key, and the one grant that crosses a project.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "runtime identity"
gcloud iam service-accounts describe "$READER_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1 \
  || gcloud iam service-accounts create "$READER_SA" \
       --display-name="Odoo reader (Cloud Run job)" --project="$PROJECT"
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
       --display-name="Odoo reader schedule" --project="$PROJECT"
c_ok "$SCHEDULER_SA_EMAIL"

c_step "secret: ${JIRA_KEY_SECRET_ID}"
if gcloud secrets describe "$JIRA_KEY_SECRET_ID" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud secrets create "$JIRA_KEY_SECRET_ID" --replication-policy=automatic --project="$PROJECT"
  c_ok "created (no version yet)"
fi
retry gcloud secrets add-iam-policy-binding "$JIRA_KEY_SECRET_ID" --project="$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/secretmanager.secretAccessor" \
  --quiet >/dev/null
c_ok "secretAccessor (secret-scoped)"

if gcloud secrets versions list "$JIRA_KEY_SECRET_ID" --project="$PROJECT" \
     --filter='state:ENABLED' --format='value(name)' 2>/dev/null | grep -q .; then
  c_ok "has an enabled version"
else
  c_warn "NO VERSION — the job cannot authenticate to Jira until you add one."
  echo "      Odoo → Preferences → Account Security → New API Key, then pipe it:"
  echo "      pbpaste | tr -d '\\n' | gcloud secrets versions add ${JIRA_KEY_SECRET_ID} \\"
  echo "        --data-file=- --project=${PROJECT}"
  echo
  echo "      The key inherits everything its user can see. Ask for a"
  echo "      dedicated read-only user scoped to res.partner / hr.employee /"
  echo "      project.project; an admin key also reads payroll."
fi

c_step "state bucket gs://${STATE_BUCKET}"
# What the sync last published. Uniform access, no public access, versioned so a
# bad write can be rolled back by hand; old versions expire after 7 days.
if gcloud storage buckets describe "gs://${STATE_BUCKET}" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud storage buckets create "gs://${STATE_BUCKET}" --project="$PROJECT" \
    --location="$REGION" --uniform-bucket-level-access --public-access-prevention
  gcloud storage buckets update "gs://${STATE_BUCKET}" --versioning >/dev/null
  LIFECYCLE=$(mktemp)
  echo '{"rule":[{"action":{"type":"Delete"},"condition":{"daysSinceNoncurrentTime":7}}]}' \
    > "$LIFECYCLE"
  gcloud storage buckets update "gs://${STATE_BUCKET}" --lifecycle-file="$LIFECYCLE" >/dev/null
  rm -f "$LIFECYCLE"
  c_ok "created"
fi
# Bucket-scoped, never project-level: objectUser covers read, and the
# overwrite-with-precondition the state is saved with.
retry gcloud storage buckets add-iam-policy-binding "gs://${STATE_BUCKET}" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/storage.objectUser" \
  --quiet >/dev/null
c_ok "${READER_SA} may read and write its state (bucket-scoped)"

if [[ -z "$JIRA_USER" ]]; then
  c_warn "JIRA_USER is empty — set it before 40_deploy.sh"
fi
