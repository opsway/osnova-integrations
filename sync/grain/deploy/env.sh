#!/usr/bin/env bash
# Shared configuration. Source, don't run.
set -euo pipefail

# The deployment's values (settings.example/grain-sync.env, infra/settings.sh).
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
load_settings grain-sync ORG_ID BILLING_ACCOUNT PROJECT TOPIC_PROJECT REGION \
  GRAIN_WORKSPACE JIRA_SITE STREAM_LOCATION NOT_PEOPLE SKIP_RESTRICTED BASELINE_BEFORE?

# --- projects ----------------------------------------------------------------
# PROJECT is shared by every source sync, not one project per source: a project per
# source ran out — the billing account refuses a sixteenth linked project — and grain-sync is
# the component that would have needed the sixteenth. Co-locating is safe because secret access
# is bound per secret (`gcloud secrets add-iam-policy-binding`, never a project-level role), so
# this job cannot read `github-token` and github-sync cannot read `grain-token`. Keep it that way.
#
# TOPIC_PROJECT holds the topics: the seam project the first two readers published into
# claimed that "neither can reach the other's project", which was already false. What survives
# is the shape that was doing the work: publish on one topic, and nothing else, anywhere.

# --- grain -------------------------------------------------------------------
# GRAIN_WORKSPACE, the workspace slug, is part of every uid this sync writes
# (grain:{workspace}:{kind}:{id}), so it is identity, not configuration. Changing it after an
# ingest forks every node. A slug rather than Grain's workspace UUID because a uid is read by
# people.
#
# JIRA_SITE, the Jira site slug, builds the uid of a project a recording's tag names. A wrong
# value fails loudly rather than quietly: every tagged project edge is reported skipped and none
# is written. See config.py.
#
# NOT_PEOPLE: participant labels that are a room or a shared client machine rather than a
# person, comma-separated, any case (src/grain_sync/config.py).

# Pinned. Grain dates its public API versions and serves the one the caller
# names; unpinned, behaviour changes when Grain ships rather than when we deploy.
export GRAIN_API_VERSION="${GRAIN_API_VERSION:-2026-10-01}"

# NOTE: there is deliberately no MEETINGS or PROJECTS variable. Scope is every
# recording the workspace token can see, because a meeting's project is a fact no
# source states — Grain has no project field and the title is prose.
# What *may* be filtered is `restricted` recordings, below.

# SKIP_RESTRICTED, from the settings and required there (true or false): whether
# recordings shared in Grain with named people rather than with the workspace stay
# out of Mind. Mind's audience is the whole organisation, so `false` makes such a
# recording's title, participants, summary and action items readable by everyone
# in it (never the transcript). The deployment's decision, so no default here.
#
# BASELINE_BEFORE, from the settings, may be empty: an ISO date. A recording the
# stream has never seen that started before it is remembered silently rather than
# published as `recorded` (README, "A baseline date"). Set when the stream starts
# seeing more of a seeded workspace — `SKIP_RESTRICTED` turned off — to the date it
# did, so no scheduled run, hourly or the sweep, announces the older ones as news.
# A one-off for one execution is still `gcloud run jobs execute
# --update-env-vars=BASELINE_BEFORE=…`.

# --- destination -------------------------------------------------------------
# No grain-changed and no observer subscription: they carried the transcript for
# the graph's agents and are deleted with Mycelium.

# --- the grain-ingested stream -----------------------------------
# One record per fact change about a recording, for osnova-connector, which maps
# them to OSNOVA's Mind. Summary and action items, never the transcript
# (src/grain_sync/stream.py). In TOPIC_PROJECT, with a one-way door: publish on
# this topic and nothing else.
export INGESTED_TOPIC="${INGESTED_TOPIC:-grain-ingested}"
# The consumer's subscription, created by connectors/osnova/deploy/50_subscriptions.sh.
# 40_deploy.sh refuses to deploy until it exists: a topic with no subscription
# discards what it is given.
export INGESTED_SUB="${INGESTED_SUB:-grain-ingested-osnova}"
# What the stream has published, per recording — digests, never content. A Firestore
# database of its own in this project, so the grant can be conditioned on it alone.
export STREAM_DATABASE="${STREAM_DATABASE:-grain-ingest}"
# STREAM_LOCATION, the database's location, comes from the settings.

# Publishing is opt-in, deliberately. A misconfigured run should be inert rather
# than announce under a wrong workspace slug — or, if the Workspace Access Token
# were ever replaced by a narrower credential, try to announce the corpus
# deleted (the guardrail halts that run; a dry run shows it first).
# Given in the environment (DRY_RUN=false ./deploy/40_deploy.sh), it is deployed as
# given. Not given, 40_deploy.sh keeps the deployed job's value, and only a first
# deploy takes the default below (resolve_dry_run): a redeploy to ship code never
# changes whether the lane publishes. On 2026-12-03 a bare redeploy put jira-sync
# back on true and OpsWay's Jira feed went quiet for an hour.
DRY_RUN_GIVEN="${DRY_RUN:+yes}"
export DRY_RUN="${DRY_RUN:-true}"

# How far back an ordinary run lists, in days. `0` lists everything.
#
# Measured on the first live run: a workspace holds thousands of recordings and
# Grain pages them about eighteen at a time, so a full listing is hundreds of
# requests against a 300-per-minute budget shared by the whole workspace. Hourly,
# that is thousands of requests a day to notice a handful of new meetings, and it
# earned a run of 429s the first time it ran.
#
# So the cadence is split, as recommended anyway (it
# lists Grain recordings as a periodic "batch existence check", not a per-run
# one): the hourly run is windowed and cheap and tombstones nothing, and the
# nightly sweep lists everything, is the only run that may announce a deletion,
# and is the run that seeds the stream.
export LOOKBACK_DAYS="${LOOKBACK_DAYS:-7}"

# An explicit ISO-8601 lower bound, overriding LOOKBACK_DAYS. For a deliberate
# one-off. Like any windowed run, it announces no deletion.
export SINCE="${SINCE:-}"

# --- schedule ----------------------------------------------------------------
# Hourly. Not chosen for cost — a full run is ~9 of the 18,000 requests an hour
# Grain allows — but for how fresh the meeting record needs to be: a meeting is
# the only source here where somebody may ask about it the same afternoon, and
# Grain finishes processing minutes after the call ends.
#
# The other syncs are hourly at most and mostly nightly. They are diffing records
# that change for weeks; a recording is final almost immediately and then only its
# participant resolution moves.
export SCHEDULE="${SCHEDULE:-15 * * * *}"
# The existence check: one full listing a night, and the only run that can
# tombstone. 03:20 UTC, away from the hourly runs and from odoo-sync's window.
export SWEEP_SCHEDULE="${SWEEP_SCHEDULE:-20 3 * * *}"
export TIMEZONE="${TIMEZONE:-Etc/UTC}"

# --- identity ----------------------------------------------------------------
# The scheduler holds two verbs on one job: run it, and run it with an override.
# The second is not in `roles/run.invoker` and its absence fails silently — the
# scheduler reports `status.code: 7` and no execution is created — so 40_deploy.sh
# defines a custom role rather than reaching for `roles/run.developer`, which
# would let the scheduler edit the job it triggers.
export READER_SA="${READER_SA:-grain-sync}"
export READER_SA_EMAIL="${READER_SA}@${PROJECT}.iam.gserviceaccount.com"
export SCHEDULER_SA="${SCHEDULER_SA:-grain-sync-scheduler}"
export SCHEDULER_SA_EMAIL="${SCHEDULER_SA}@${PROJECT}.iam.gserviceaccount.com"

# --- secrets -----------------------------------------------------------------
export GRAIN_TOKEN_SECRET_ID="${GRAIN_TOKEN_SECRET_ID:-grain-token}"

# --- images ------------------------------------------------------------------
export REPO_NAME="${REPO_NAME:-osnova}"
export JOB="${JOB:-grain-sync}"
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO_NAME}/${JOB}"

c_ok()   { printf '\033[32m  ok\033[0m   %s\n' "$*"; }
c_warn() { printf '\033[33m warn\033[0m   %s\n' "$*"; }
c_err()  { printf '\033[31m fail\033[0m   %s\n' "$*"; }
c_step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

# What 40_deploy.sh deploys DRY_RUN as, and why: the environment's value if given;
# else the deployed job's; else, with no job yet, true. A job that cannot be read, or
# whose DRY_RUN is neither true nor false, refuses the deploy rather than guess.
resolve_dry_run() {
  local why job
  if [[ -n "$DRY_RUN_GIVEN" ]]; then
    why="set in the environment"
  elif job=$(gcloud run jobs describe "$JOB" --project="$PROJECT" --region="$REGION" \
      --format=json 2>/dev/null); then
    DRY_RUN=$(python3 -c '
import json,sys
c=json.load(sys.stdin)["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
print(next((e.get("value","") for e in c.get("env",[]) if e["name"]=="DRY_RUN"),""))' \
      <<<"$job" 2>/dev/null) || DRY_RUN=""
    why="kept from the deployed ${JOB}"
  elif job=$(gcloud run jobs list --project="$PROJECT" --region="$REGION" \
      --format='value(metadata.name)' 2>/dev/null) && ! grep -qx "$JOB" <<<"$job"; then
    DRY_RUN=true
    why="no ${JOB} deployed yet, so the safe default"
  else
    c_err "could not read ${JOB}'s DRY_RUN — set DRY_RUN=true or DRY_RUN=false explicitly"
    exit 1
  fi
  case "$DRY_RUN" in
    true|false) ;;
    *) c_err "DRY_RUN is '${DRY_RUN}' (${why}) — set DRY_RUN=true or DRY_RUN=false explicitly"
       exit 1 ;;
  esac
  export DRY_RUN
  c_ok "DRY_RUN=${DRY_RUN} — ${why}"
}

# IAM is eventually consistent: a service account created a moment ago is not yet
# visible to add-iam-policy-binding, which fails with "does not exist" — an error
# that reads as a typo rather than as a race.
retry() {
  local n=0
  until "$@"; do
    n=$((n+1))
    [[ $n -ge 6 ]] && { c_err "gave up after ${n} attempts: $*"; return 1; }
    sleep $((n * 2))
  done
}

require_gcloud() {
  command -v gcloud >/dev/null || { c_err "gcloud not found"; exit 1; }
  local who
  who=$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null)
  [[ -n "$who" ]] || { c_err "not logged in: gcloud auth login"; exit 1; }
  # An *active* account is not a live credential. A refresh token that has
  # expired still lists as active, and every subsequent call fails with a
  # reauthentication error that the scripts' own `2>/dev/null` swallows — so a
  # resource that exists reports as missing, and a fail-closed check reports the
  # wrong reason. Mint a token and find out here instead.
  gcloud auth print-access-token >/dev/null 2>&1 \
    || { c_err "credentials for ${who} have expired: gcloud auth login"; exit 1; }
}
