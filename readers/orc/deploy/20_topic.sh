#!/usr/bin/env bash
# orc-ingested, and this job's right to publish on it and nothing else.
#
# No subscription here: its one consumer, osnova-connector, owns its push subscription and
# dead-letter topic (connectors/osnova/deploy/50_subscriptions.sh).
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "topic ${INGESTED_TOPIC} in ${TOPIC_PROJECT}"
gcloud pubsub topics describe "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1 \
  || gcloud pubsub topics create "$INGESTED_TOPIC" --project="$TOPIC_PROJECT"
c_ok "$INGESTED_TOPIC"

retry gcloud pubsub topics add-iam-policy-binding "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/pubsub.publisher" \
  --quiet >/dev/null
c_ok "${READER_SA} may publish to ${INGESTED_TOPIC}, and only publish"

# A day: the hourly job republishes the state it reads, so an older message is only an older
# copy; the task job's rows are news within minutes or not at all.
# What it holds: organization names, ORC's spend figures and trial dates, and, from the task job,
# task rooms' ids, environments and the address of each room's creator; no message text, no
# secret.
gcloud pubsub topics update "$INGESTED_TOPIC" --project="$TOPIC_PROJECT" \
  --message-retention-duration=1d >/dev/null 2>&1 \
  && c_ok "retention: 1 day" || c_warn "could not set retention on ${INGESTED_TOPIC}"
