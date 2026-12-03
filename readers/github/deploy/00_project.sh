#!/usr/bin/env bash
# Create the project, link billing, enable APIs. Idempotent.
#
# Its own project on purpose: a public endpoint holding the App's private key shares
# a blast radius with nothing else.

source "$(dirname "$0")/env.sh"
require_gcloud

c_step "project $PROJECT"
if gcloud projects describe "$PROJECT" >/dev/null 2>&1; then
  c_ok "already exists"
else
  gcloud projects create "$PROJECT" --name="Osnova GitHub Reader" --organization="$ORG_ID"
  c_ok "created"
fi

linked=$(gcloud billing projects describe "$PROJECT" \
  --format='value(billingAccountName)' 2>/dev/null || echo "")
if [[ -n "$linked" ]]; then
  c_ok "billing already linked"
else
  gcloud billing projects link "$PROJECT" --billing-account="$BILLING_ACCOUNT"
  c_ok "billing linked"
fi

c_step "APIs"
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  pubsub.googleapis.com \
  logging.googleapis.com \
  monitoring.googleapis.com \
  --project="$PROJECT"
c_ok "enabled"
