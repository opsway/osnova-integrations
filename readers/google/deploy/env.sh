#!/usr/bin/env bash
# Shared configuration for every deploy script. Source, don't run.
#
set -euo pipefail

# The deployment's values (settings.example/google-reader.env, infra/settings.sh): the
# organisation (ORG_ID, BILLING_ACCOUNT, WORKSPACE_DOMAIN, WORKSPACE_CUSTOMER_ID), the projects,
# the region, the mailbox scope and the alert address.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
load_settings google-reader ORG_ID BILLING_ACCOUNT WORKSPACE_DOMAIN WORKSPACE_CUSTOMER_ID \
  IDENTITY_PROJECT GRAPH_PROJECT TOPIC_PROJECT REGION FIRESTORE_LOCATION \
  EMBED_PROJECT DIRECTORY_ADMIN_EMAIL EXCLUDED_ORG_UNITS MONITORED_MAILBOXES EXCLUDED_MAILBOXES \
  ALERT_EMAIL EXCLUDED_EMAIL_PARTICIPANTS?

# --- projects ---------------------------------------------------------------
# IDENTITY_PROJECT is the blast radius: whoever can mint tokens there can read every mailbox
# in scope. Keep its IAM tiny and separate from everything else.
#
# GRAPH_PROJECT and TOPIC_PROJECT are not the same *concept*, even when they are the same
# project, and conflating them under one name cost three broken deploys: GRAPH_PROJECT also
# derives service-account addresses, so repointing the topic silently repointed identities at
# a project where they did not exist.
#
# GRAPH_PROJECT  = where the topics' project's SAs, APIs and org policies are
# TOPIC_PROJECT  = where this lane publishes. The runner may publish to exactly one topic
#                  there and holds no project role in it at all.

# --- region -----------------------------------------------------------------
# REGION and FIRESTORE_LOCATION: EU on purpose. This pipeline processes EU employee personal
# data and data residency is part of the DPIA, not an afterthought.

# --- body access ------------------------------------------------------------
# The highest-consequence setting here. true = gmail.readonly, message bodies
# are read and published to the graph queue. false = gmail.metadata, bodies are
# not obtainable at all.
#
# Whatever this says must match the scopes on the domain-wide delegation entry,
# the DPIA, and the staff notice.
export INCLUDE_BODIES="${INCLUDE_BODIES:-true}"
export MAX_BODY_CHARS="${MAX_BODY_CHARS:-100000}"
export STRIP_QUOTED_REPLIES="${STRIP_QUOTED_REPLIES:-true}"

# --- thread context -----------------------------------------------
# Attach the thread's earlier messages to each record. Needed because "Yes, I
# confirm" cannot be interpreted alone and the graph holds no bodies to
# reconstruct the question from.
#
# This is what makes the pipeline read mail sent BEFORE go-live: a reply pulls
# its parents whenever they were sent. an earlier decision's "historical mail is never
# fetched" does not hold with this on. The honest claim becomes: historical mail
# is never searched or bulk-fetched; a pre-go-live message is read only when its
# conversation continued after go-live. Change the staff notice with this flag,
# not after it.
export INCLUDE_THREAD_CONTEXT="${INCLUDE_THREAD_CONTEXT:-true}"
# Total budget for attached context. Truncation drops the OLDEST messages.
export MAX_THREAD_CONTEXT_CHARS="${MAX_THREAD_CONTEXT_CHARS:-400000}"
# Per-message cap inside the context, so one pathological mail cannot eat the
# whole budget and starve the twenty messages around it.
export MAX_THREAD_MESSAGE_CHARS="${MAX_THREAD_MESSAGE_CHARS:-20000}"
# gzip the payload above this size. Smaller records stay plain JSON
# so they can still be read in the Pub/Sub console.
export COMPRESS_ABOVE_BYTES="${COMPRESS_ABOVE_BYTES:-16384}"

# --- embeddings ---------------------------------------------------
# EMBED_PROJECT, from the settings, is the project that pays for Vertex.
# EMBED_REGION defaults to REGION.
export EMBED_REGION="${EMBED_REGION:-$REGION}"
# Pinned with its version. An unversioned name is a moving pointer and nothing
# errors when it moves — the new vectors simply stop matching the old ones.
export EMBED_MODEL="${EMBED_MODEL:-text-multilingual-embedding-002}"

# --- calendar ----------------------------------------------------
# The calendar lane: each in-scope mailbox's primary calendar, every
# CALENDAR_CRON_MINUTES, changes and "starting soon" to CALENDAR_TOPIC. Needs
# calendar.readonly on the domain-wide delegation entry.
export CALENDAR_ENABLED="${CALENDAR_ENABLED:-true}"
export CALENDAR_REMINDER_LEAD_MINUTES="${CALENDAR_REMINDER_LEAD_MINUTES:-30}"
export CALENDAR_CRON_MINUTES="${CALENDAR_CRON_MINUTES:-5}"

# --- retention --------------------------------------------------------------
# 0 = forward-only. Historical mail is never listed or fetched; the graph
# builds from go-live onward. Raising this is a DPIA change, not a config tweak.
export INITIAL_BACKFILL_DAYS="${INITIAL_BACKFILL_DAYS:-0}"

# --- identities -------------------------------------------------------------
export READER_SA="mail-reader"          # impersonates mailboxes. No keys, ever.
export RUNNER_SA="mailgraph-runner"     # what Cloud Run runs as
export PUSHER_SA="pubsub-pusher"        # mints OIDC tokens for push -> Cloud Run
export SCHEDULER_SA="mailgraph-cron"    # Cloud Scheduler identity

export READER_SA_EMAIL="${READER_SA}@${IDENTITY_PROJECT}.iam.gserviceaccount.com"
export RUNNER_SA_EMAIL="${RUNNER_SA}@${IDENTITY_PROJECT}.iam.gserviceaccount.com"
export PUSHER_SA_EMAIL="${PUSHER_SA}@${IDENTITY_PROJECT}.iam.gserviceaccount.com"
export SCHEDULER_SA_EMAIL="${SCHEDULER_SA}@${IDENTITY_PROJECT}.iam.gserviceaccount.com"

# Google's own publisher for Gmail push. Fixed, documented address.
export GMAIL_PUSH_SA="gmail-api-push@system.gserviceaccount.com"

# --- pub/sub ----------------------------------------------------------------
export GMAIL_TOPIC="gmail-changes"                # identity project
export INGESTED_TOPIC="message-ingested"          # graph project
export GMAIL_SUB="gmail-changes-push"             # identity project
# Calendar changes. One push subscriber: osnova-connector (Mind).
# calendar-processor, the graph's calendar lane, is gone with Mycelium.
export CALENDAR_TOPIC="${CALENDAR_TOPIC:-calendar-ingested}"   # graph project

export GMAIL_TOPIC_PATH="projects/${IDENTITY_PROJECT}/topics/${GMAIL_TOPIC}"
export INGESTED_TOPIC_PATH="projects/${TOPIC_PROJECT}/topics/${INGESTED_TOPIC}"
export CALENDAR_TOPIC_PATH="projects/${TOPIC_PROJECT}/topics/${CALENDAR_TOPIC}"

# --- service ----------------------------------------------------------------
export SERVICE_NAME="${SERVICE_NAME:-mailgraph-ingest}"
export REPO_NAME="${REPO_NAME:-mailgraph}"
export IMAGE="${REGION}-docker.pkg.dev/${IDENTITY_PROJECT}/${REPO_NAME}/${SERVICE_NAME}"

# --- workspace scoping ------------------------------------------------------
# From the settings: DIRECTORY_ADMIN_EMAIL (the admin the Directory read impersonates),
# EXCLUDED_ORG_UNITS, and the mailbox scope.
#
# MONITORED_MAILBOXES is THE allowlist, and the primary scope control. Since domain-wide
# delegation cannot be scoped to an OU, this is the only thing standing between the
# credential and every mailbox in the domain. Comma-separated addresses, or `*` alone for the
# whole domain: every account, those created later included, unless an excluded OU
# or EXCLUDED_MAILBOXES vetoes it.
#
# EXCLUDED_MAILBOXES is the per-address veto, applied **after** the allowlist admits an
# address. An address in both lists is not read, so adding to the allowlist alone does nothing.
#
# Neither may be empty: 40_deploy.sh refuses, because gcloud replaces the whole env set and a
# list that empties silently turns a per-person decision into "read everyone".

# --- helpers ----------------------------------------------------------------
c_ok()   { printf '\033[32m  ok\033[0m   %s\n' "$*"; }
c_warn() { printf '\033[33m warn\033[0m   %s\n' "$*"; }
c_err()  { printf '\033[31m fail\033[0m   %s\n' "$*"; }
c_step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

require_gcloud() {
  command -v gcloud >/dev/null || { c_err "gcloud not found"; exit 1; }
  gcloud auth list --filter=status:ACTIVE --format='value(account)' | grep -q . \
    || { c_err "no active gcloud account; run: gcloud auth login"; exit 1; }
}
