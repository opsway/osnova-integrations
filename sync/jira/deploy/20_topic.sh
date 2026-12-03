#!/usr/bin/env bash
# The queue between this reader and whatever processes it.
#
# The topic lives in the seam project, not here and not in the graph's. The
# reader gets publish on this one topic and nothing else; a processor gets
# subscribe on its own subscription. Neither can reach the other's project.
#
# One topic per source, one subscription per processor: adding a second
# processor later is a new subscription, changing nothing that already runs.
source "$(dirname "$0")/env.sh"; require_gcloud

c_step "topic ${CHANGED_TOPIC} in ${TOPIC_PROJECT}"
gcloud pubsub topics describe "$CHANGED_TOPIC" --project="$TOPIC_PROJECT" >/dev/null 2>&1 \
  || gcloud pubsub topics create "$CHANGED_TOPIC" --project="$TOPIC_PROJECT"
c_ok "$CHANGED_TOPIC"

c_step "publish, and only publish"
retry gcloud pubsub topics add-iam-policy-binding "$CHANGED_TOPIC" --project="$TOPIC_PROJECT" \
  --member="serviceAccount:${READER_SA_EMAIL}" --role="roles/pubsub.publisher" \
  --quiet >/dev/null
c_ok "${READER_SA} may publish to ${CHANGED_TOPIC}"
c_ok "and holds no subscribe, no other topic, no project role there"

c_step "retention"
# Long enough that a processor can be broken over a weekend and lose nothing;
# short enough that this is a queue rather than a store. Jira is the system of
# record, not Pub/Sub.
gcloud pubsub topics update "$CHANGED_TOPIC" --project="$TOPIC_PROJECT" \
  --message-retention-duration=7d >/dev/null 2>&1 \
  && c_ok "7 days" || c_warn "could not set retention"

# No subscription here. The topic's one consumer is osnova-connector, whose
# push subscriptions `jira-changed-osnova` and `jira-changed-support` (repo
# Are created by connectors/osnova/deploy/50_subscriptions.sh. The pull subscription this
# script used to create, `jira-changed-observer`, was for graph agents and is
# deleted with Mycelium: a pull subscription nobody
# owns is a copy of the stream anyone with project access can read.
