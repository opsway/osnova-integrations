#!/usr/bin/env bash
# The connector's two identities: the runner (reads its one secret, nothing else) and the push
# service account Pub/Sub signs its pushes as. No keys exist for either.

source "$(dirname "$0")/env.sh"
require_gcloud

c_step "service accounts"
for sa in "$RUNNER_SA" "$PUSH_SA"; do
  if gcloud iam service-accounts describe "${sa}@${PROJECT}.iam.gserviceaccount.com" --project="$PROJECT" >/dev/null 2>&1; then
    c_ok "$sa exists"
  else
    gcloud iam service-accounts create "$sa" --project="$PROJECT" --display-name="$sa"
    c_ok "created $sa"
  fi
done

c_step "Pub/Sub may mint the push identity's OIDC tokens"
number="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
gcloud iam service-accounts add-iam-policy-binding "$PUSH_SA_EMAIL" --project="$PROJECT" \
  --member="serviceAccount:service-${number}@gcp-sa-pubsub.iam.gserviceaccount.com" \
  --role="roles/iam.serviceAccountTokenCreator" >/dev/null
c_ok "pubsub service agent → token creator on $PUSH_SA"
