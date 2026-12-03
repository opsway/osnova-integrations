#!/usr/bin/env bash
# The grain-ingested stream's memory: a Firestore database of its own in this
# project, and this job's access to that database only.
#
# It holds, per recording, the digests the stream last published (`version`,
# `notes_version`) and whether it was a go-live baseline — no title, no summary,
# no address. A database of its own rather than the project's (default), because an
# IAM condition on one named database is the narrowest grant Firestore offers, and
# this project is shared by every sync.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "Firestore API in ${PROJECT}"
gcloud services enable firestore.googleapis.com --project="$PROJECT" >/dev/null
c_ok "enabled"

c_step "database ${STREAM_DATABASE} (${STREAM_LOCATION})"
if gcloud firestore databases describe --database="$STREAM_DATABASE" \
     --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud firestore databases create --database="$STREAM_DATABASE" \
    --location="$STREAM_LOCATION" --type=firestore-native \
    --delete-protection --project="$PROJECT" >/dev/null
  c_ok "created, with delete protection"
fi

c_step "${READER_SA} may read and write that database, and no other"
retry gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/datastore.user" \
  --condition="expression=resource.name==\"projects/${PROJECT}/databases/${STREAM_DATABASE}\",title=grain-ingest-only,description=grain-sync reaches its own Firestore database only" \
  --quiet >/dev/null
c_ok "datastore.user, conditioned on databases/${STREAM_DATABASE}"
