#!/usr/bin/env bash
# Enable only the APIs each project actually needs.

source "$(dirname "$0")/env.sh"
require_gcloud

IDENTITY_APIS=(
  gmail.googleapis.com                  # mailbox metadata
  calendar-json.googleapis.com          # primary calendars, read-only
  admin.googleapis.com                  # Directory: who exists, which OU
  iamcredentials.googleapis.com         # signJwt — the keyless impersonation
  pubsub.googleapis.com                 # Gmail push
  firestore.googleapis.com              # per-mailbox sync state
  run.googleapis.com
  cloudbuild.googleapis.com
  artifactregistry.googleapis.com
  cloudscheduler.googleapis.com
  logging.googleapis.com
  monitoring.googleapis.com
  cloudresourcemanager.googleapis.com
  orgpolicy.googleapis.com               # SA-key block, domain-restricted sharing
)
# Deliberately NOT enabled: appsmarket-component.googleapis.com.
# The Marketplace-app path was tried and abandoned — the domain install never
# granted the service account impersonation rights. Access comes from a
# domain-wide delegation entry instead.

GRAPH_APIS=(
  pubsub.googleapis.com
  run.googleapis.com
  logging.googleapis.com
  monitoring.googleapis.com
)

c_step "enabling APIs on $IDENTITY_PROJECT"
gcloud services enable "${IDENTITY_APIS[@]}" --project="$IDENTITY_PROJECT"
c_ok "identity APIs enabled"

c_step "enabling APIs on $GRAPH_PROJECT"
gcloud services enable "${GRAPH_APIS[@]}" --project="$GRAPH_PROJECT"
c_ok "graph APIs enabled"

c_step "firestore database (native mode) in $IDENTITY_PROJECT"
if gcloud firestore databases describe --database='(default)' \
     --project="$IDENTITY_PROJECT" >/dev/null 2>&1; then
  c_ok "firestore already provisioned"
else
  gcloud firestore databases create \
    --location="$FIRESTORE_LOCATION" \
    --type=firestore-native \
    --project="$IDENTITY_PROJECT"
  c_ok "firestore created in $FIRESTORE_LOCATION"
fi

# Losing this database loses every per-mailbox checkpoint. In forward-only mode
# that is not merely a re-sync — mailboxes would re-anchor at "now" and whatever
# arrived in between is gone for good. Cheap insurance.
gcloud firestore databases update --database='(default)' \
  --project="$IDENTITY_PROJECT" --delete-protection >/dev/null 2>&1 \
  && c_ok "firestore delete protection enabled" \
  || c_warn "could not enable firestore delete protection"
