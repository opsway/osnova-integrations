#!/usr/bin/env bash
# orc-task-reader's cursor: a bucket of its own, and the reader's right to read and write in it.
#
# The cursor is one small object (src/orc_reader/cursor.py), written after each run's records are
# published. Lost, the next run starts at ORC's head: nothing older is sent, nothing is replayed.
source "$(dirname "$0")/env.sh"; require_gcloud; load_task_settings

c_step "state bucket gs://${TASK_STATE_BUCKET}"
# Uniform access, no public access, versioned so a bad write can be rolled back by hand; old
# versions expire after 7 days. As sync/jira's state bucket.
if gcloud storage buckets describe "gs://${TASK_STATE_BUCKET}" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud storage buckets create "gs://${TASK_STATE_BUCKET}" --project="$PROJECT" \
    --location="$REGION" --uniform-bucket-level-access --public-access-prevention
  gcloud storage buckets update "gs://${TASK_STATE_BUCKET}" --versioning >/dev/null
  LIFECYCLE=$(mktemp)
  echo '{"rule":[{"action":{"type":"Delete"},"condition":{"daysSinceNoncurrentTime":7}}]}' \
    > "$LIFECYCLE"
  gcloud storage buckets update "gs://${TASK_STATE_BUCKET}" --lifecycle-file="$LIFECYCLE" >/dev/null
  rm -f "$LIFECYCLE"
  c_ok "created"
fi
# Bucket-scoped, never project-level: objectUser covers the read and the
# overwrite-with-precondition the cursor is saved with.
retry gcloud storage buckets add-iam-policy-binding "gs://${TASK_STATE_BUCKET}" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/storage.objectUser" \
  --quiet >/dev/null
c_ok "${READER_SA} may read and write its cursor (bucket-scoped)"
