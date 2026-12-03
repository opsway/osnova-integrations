#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "project ${PROJECT}"
if gcloud projects describe "$PROJECT" >/dev/null 2>&1; then
  c_ok "already exists"
else
  gcloud projects create "$PROJECT" --organization="$ORG_ID" --name="OSnova Jira sync"
  c_ok "created"
fi

c_step "billing"
if gcloud billing projects describe "$PROJECT" \
     --format='value(billingEnabled)' 2>/dev/null | grep -q True; then
  c_ok "already linked"
else
  gcloud billing projects link "$PROJECT" --billing-account="$BILLING_ACCOUNT"
  c_ok "linked"
fi

c_step "APIs"
gcloud services enable \
  run.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  cloudscheduler.googleapis.com \
  pubsub.googleapis.com \
  orgpolicy.googleapis.com \
  --project="$PROJECT"
c_ok "run, artifactregistry, secretmanager, scheduler, pubsub, orgpolicy"

c_step "org policy: no service account keys"
POLICY=$(mktemp)
cat > "$POLICY" <<YAML
name: projects/${PROJECT}/policies/iam.disableServiceAccountKeyCreation
spec:
  rules:
  - enforce: true
YAML
gcloud org-policies set-policy "$POLICY" --project="$PROJECT" >/dev/null 2>&1 \
  && c_ok "exportable keys disabled" \
  || c_warn "could not set (needs roles/orgpolicy.policyAdmin)"
rm -f "$POLICY"
