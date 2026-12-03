#!/usr/bin/env bash
# The service account, its two secrets, and the topic it may publish to.
#
#   github-reader@ (this project)  runs Cloud Run. Reads two secrets, writes its own logs
#                                  and metrics. Publishes to ONE topic in the topic
#                                  project, and holds no role there besides.
#
# The topic's consumer is osnova-connector's push subscription, which
# connectors/osnova/deploy/50_subscriptions.sh creates; no pull subscription is made
# here (topics are delivered by push only, to our own connector).

source "$(dirname "$0")/env.sh"
require_gcloud

c_step "service account"
if gcloud iam service-accounts describe "$READER_SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "$READER_SA exists"
else
  gcloud iam service-accounts create "$READER_SA" --project="$PROJECT" --display-name="$READER_SA" \
    --description="Cloud Run runtime for the GitHub reader. Holds the App's key."
  c_ok "created $READER_SA"
fi

c_step "secrets"
for sid in "$WEBHOOK_SECRET_ID" "$PRIVATE_KEY_ID"; do
  if gcloud secrets describe "$sid" --project="$PROJECT" >/dev/null 2>&1; then
    c_ok "secret $sid exists"
  else
    gcloud secrets create "$sid" --project="$PROJECT" --replication-policy=user-managed \
      --locations="$REGION"
    c_ok "created secret $sid (no version yet)"
  fi
  gcloud secrets add-iam-policy-binding "$sid" --project="$PROJECT" \
    --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/secretmanager.secretAccessor" >/dev/null
  c_ok "reader may read $sid"
done
c_warn "Secret VALUES are not set by this script. Add them yourself, from the App's settings:"
echo
echo "  printf %s 'THE-WEBHOOK-SECRET' | gcloud secrets versions add ${WEBHOOK_SECRET_ID} \\"
echo "      --project=${PROJECT} --data-file=-"
echo "  gcloud secrets versions add ${PRIVATE_KEY_ID} --project=${PROJECT} \\"
echo "      --data-file=<app-name>.<date>.private-key.pem"
echo
c_warn "Then delete the downloaded .pem: Secret Manager is its only home."

c_step "reader roles in $PROJECT"
for role in roles/logging.logWriter roles/monitoring.metricWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:${READER_SA_EMAIL}" \
    --role="$role" --condition=None >/dev/null
  c_ok "reader: $role"
done

c_step "topic $EVENTS_TOPIC in $TOPIC_PROJECT"
if gcloud pubsub topics describe "$EVENTS_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1; then
  c_ok "exists"
else
  gcloud pubsub topics create "$EVENTS_TOPIC" --project="$TOPIC_PROJECT" \
    --message-retention-duration=7d
  c_ok "created"
fi
# Topic-scoped, never project-scoped: a project role would let it publish to anything there.
gcloud pubsub topics add-iam-policy-binding "$EVENTS_TOPIC" --project="$TOPIC_PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/pubsub.publisher" >/dev/null
c_ok "reader may publish to $EVENTS_TOPIC (topic-scoped only)"
