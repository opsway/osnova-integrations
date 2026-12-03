#!/usr/bin/env bash
# The queue between this sync and whatever processes it.
#
# One topic per source, one subscription per processor, so adding a second
# processor later is a new subscription and changes nothing that already runs.
# The sync gets publish on this one topic and nothing else; a processor gets
# subscribe on its own subscription, when it exists.
#
# The topic lives in example-topics, a GCP project id kept after Mycelium itself
# was retired, beside the other readers' topics.
source "$(dirname "$0")/env.sh"; require_gcloud

# No `grain-changed`. It carried the transcript for the graph's agents, and it
# and its pull subscription `grain-changed-observer` are deleted with Mycelium

# --- grain-ingested ----------------------------------------------
# The sync may publish here and do nothing else. No subscription is created
# here — its one consumer, osnova-connector, owns its push subscription and
# dead-letter topic (connectors/osnova/deploy/50_subscriptions.sh), and
# 40_deploy.sh refuses to deploy until that subscription exists.
c_step "topic ${INGESTED_TOPIC} in ${TOPIC_PROJECT}"
gcloud pubsub topics describe "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1 \
  || gcloud pubsub topics create "$INGESTED_TOPIC" --project="$TOPIC_PROJECT"
c_ok "$INGESTED_TOPIC"

retry gcloud pubsub topics add-iam-policy-binding "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/pubsub.publisher" \
  --quiet >/dev/null
c_ok "${READER_SA} may publish to ${INGESTED_TOPIC}, and only publish"

# Seven days, so a connector broken over a weekend loses nothing. What it holds:
# titles, participants, Grain's summary and action items — never a transcript.
gcloud pubsub topics update "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" \
  --message-retention-duration=7d >/dev/null 2>&1 \
  && c_ok "retention: 7 days" || c_warn "could not set retention on ${INGESTED_TOPIC}"
