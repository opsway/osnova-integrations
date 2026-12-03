#!/usr/bin/env bash
# Shared configuration for the GitHub reader's deploy scripts. Source, don't run.
set -euo pipefail

# The deployment's values (settings.example/github-reader.env, infra/settings.sh).
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
load_settings github-reader ORG_ID BILLING_ACCOUNT PROJECT TOPIC_PROJECT REGION \
  APP_ID EXPECTED_ACCOUNT ORG_DOMAINS LOGIN_EMAILS?

# PROJECT: its own project. This service is publicly reachable and holds the App's private
# key, so it shares a project with no other credential.
# TOPIC_PROJECT: where it publishes, the topics beside osnova-connector.
# Topic-scoped publish there, and nothing else.

# --- github -----------------------------------------------------------------
# APP_ID: the GitHub App, owned by and installed on EXPECTED_ACCOUNT. Its id is
# on the App's settings page; it is not a secret.
# EXPECTED_ACCOUNT: deliveries about any other account are refused, even when correctly signed.
# ORG_DOMAINS: the organization's mail domains, comma-separated: a member's verified-domain
# address on one of them is the address Mind knows them by.
# LOGIN_EMAILS: people GitHub can't name by a verified-domain address: "login=address;login=address".
# Semicolons here, as a habit from the other readers' lists; 20_deploy.sh turns them into
# the commas the service reads. May be empty.

# --- identity, topic, secrets -------------------------------------------------
export READER_SA="github-reader"
export READER_SA_EMAIL="${READER_SA}@${PROJECT}.iam.gserviceaccount.com"
export EVENTS_TOPIC="github-ingested"
export WEBHOOK_SECRET_ID="github-webhook-secret"
export PRIVATE_KEY_ID="github-app-private-key"
export WEBHOOK_SECRET_NAME="projects/${PROJECT}/secrets/${WEBHOOK_SECRET_ID}/versions/latest"
export PRIVATE_KEY_NAME="projects/${PROJECT}/secrets/${PRIVATE_KEY_ID}/versions/latest"

# --- service ----------------------------------------------------------------
export SERVICE="${SERVICE:-github-reader}"
export REPO_NAME="${REPO_NAME:-osnova}"
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO_NAME}/github-reader"
# One warm instance: GitHub gives a delivery 10 seconds, and the member directory lives in
# the process (a cold one starts without it until its first read).
export MIN_INSTANCES="${MIN_INSTANCES:-1}"
# A public endpoint with unbounded autoscaling is a billing DoS.
export MAX_INSTANCES="${MAX_INSTANCES:-5}"

c_ok()   { printf '\033[32m  ok\033[0m   %s\n' "$*"; }
c_warn() { printf '\033[33m warn\033[0m   %s\n' "$*"; }
c_err()  { printf '\033[31m fail\033[0m   %s\n' "$*"; }
c_step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

require_gcloud() {
  command -v gcloud >/dev/null || { c_err "gcloud not found"; exit 1; }
  gcloud auth print-access-token >/dev/null 2>&1 \
    || { c_err "gcloud isn't signed in, or its credentials expired: gcloud auth login"; exit 1; }
}
