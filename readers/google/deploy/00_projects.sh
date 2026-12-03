#!/usr/bin/env bash
# Create the two projects and link billing. Idempotent.
#
# Two projects on purpose. Google's domain-wide delegation guidance says to
# host service accounts in dedicated projects and restrict who can edit them:
# whoever holds serviceAccountTokenCreator in the identity project can read
# every mailbox in scope. Your data engineers need broad access to the graph
# project and must not have it here.

source "$(dirname "$0")/env.sh"
require_gcloud

create_project() {
  local pid="$1" name="$2"
  if gcloud projects describe "$pid" >/dev/null 2>&1; then
    c_ok "project $pid already exists"
  else
    c_step "creating project $pid"
    gcloud projects create "$pid" \
      --name="$name" \
      --organization="$ORG_ID"
    c_ok "created $pid"
  fi

  local linked
  linked=$(gcloud billing projects describe "$pid" \
    --format='value(billingAccountName)' 2>/dev/null || echo "")
  if [[ -n "$linked" ]]; then
    c_ok "billing already linked on $pid"
  else
    gcloud billing projects link "$pid" --billing-account="$BILLING_ACCOUNT"
    c_ok "billing linked on $pid"
  fi
}

c_step "projects"
create_project "$IDENTITY_PROJECT" "MailGraph Identity"
create_project "$GRAPH_PROJECT"    "Topics"

c_step "summary"
echo "  identity : $IDENTITY_PROJECT   (mailbox access lives here)"
echo "  topics   : $GRAPH_PROJECT      (the topics osnova-connector reads)"
echo "  region   : $REGION"
