#!/usr/bin/env bash
# Shared configuration. Source, don't run.
set -euo pipefail

# The deployment's values (settings.example/jira-sync.env, infra/settings.sh).
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
load_settings jira-sync ORG_ID BILLING_ACCOUNT PROJECT TOPIC_PROJECT REGION \
  JIRA_URL JIRA_USER STATE_BUCKET JIRA_SITE? JIRA_URLS? PROJECTS?

# --- projects ----------------------------------------------------------------
# PROJECT is shared with the other syncs. A Jira API token has no service account type
# behind it — it belongs to a real person and inherits everything that person can see in Jira —
# so secret access is bound per secret, never at project level.
#
# TOPIC_PROJECT is where this sync's topic lives. The one-way door survives — publish on one
# topic and nothing else — but the separate seam project does not: it was retired
# because the property it claimed was already false.

# --- jira --------------------------------------------------------------------
# JIRA_URL: the first site. Required: guessing a tenant means sending an API token to a host
# nobody chose.
#
# JIRA_SITE: the site slug is part of every uid this sync writes (jira:{site}:{kind}:{KEY}), so
# it is identity, not configuration. Changing it after an ingest forks every node.
# Empty: derived from JIRA_URL's host.
#
# JIRA_URLS: additional tenants, comma-separated, read by the *same* job.
#
# One job, not one per site, and this is a correctness requirement rather than a
# saving. `mirror_digest` answers for the whole `jira` lane, so a job that reads
# one tenant and diffs against the lane sees every other tenant's records as
# absent from its source — and tombstones them. Combining the projections before
# the diff is what keeps the reconciler's premise true.
#
# The credential is unchanged: an Atlassian API token belongs to an account, not
# to a tenant, so a second site needs the account invited to it and nothing else.
# JIRA_USER: the account the token belongs to. Jira Cloud authenticates as
# Basic base64(email:token), so this is required, not decoration.
# PROJECTS: comma-separated project keys, or empty for every project the token can see.

# --- destination -------------------------------------------------------------
# What the sync announces. A change stream, not a dump: a message means
# something moved. osnova-connector pushes it into OSNOVA's Mind; its push
# subscription dead-letters, the topic itself needs none.
export CHANGED_TOPIC="${CHANGED_TOPIC:-jira-changed}"

# No pull subscription of our own. The topic is delivered by push to
# osnova-connector (connectors/osnova, `jira-changed-osnova`, and
# `jira-changed-support` for OSNOVA support tickets) and nothing else;
# `jira-changed-observer` existed for graph agents that never came and is
# deleted with Mycelium.

# What was last published: one object in a bucket of this
# project. The graph used to be this memory; now it is this sync's own.
# STATE_BUCKET comes from the settings (a bucket name is global).
export STATE_OBJECT="${STATE_OBJECT:-jira-sync/state.json.gz}"
# The first run with no state publishes only issues updated in this window.
export BASELINE_LOOKBACK_MINUTES="${BASELINE_LOOKBACK_MINUTES:-120}"

# Publishing is opt-in, deliberately. A misconfigured run should be inert rather
# than write a fork of every node under a wrong instance slug —
# A first deploy is a dry run; flip it only after one has been read.
# Given in the environment (DRY_RUN=false ./deploy/40_deploy.sh), it is deployed as
# given. Not given, 40_deploy.sh keeps the deployed job's value, and only a first
# deploy takes the default below (resolve_dry_run): a redeploy to ship code never
# changes whether the lane publishes. On 2026-12-03 a bare redeploy put jira-sync
# back on true and OpsWay's Jira feed went quiet for an hour.
DRY_RUN_GIVEN="${DRY_RUN:+yes}"
export DRY_RUN="${DRY_RUN:-true}"

# Bypass the diff and rewrite everything. For a deliberate backfill, and for
# recovering a run that wrote its nodes and then failed before its edges --- the
# reconciler compares node versions, so that leaves a clean diff and an
# edgeless graph that no later run would notice.
export FULL="${FULL:-false}"

# --- schedule ----------------------------------------------------------------
# Hourly, where Odoo is nightly. The difference is not preference: Odoo holds
# reference data that changes daily at most, and Jira holds work in progress
# that changes all day. A mirror of an issue tracker that is sixteen hours stale
# is wrong in a way anyone looking at it can see.
#
# The cost of hourly is bounded by the reconciler: a run with nothing to do is
# one JQL search for one field plus one digest read.
#
# Every 15 minutes since 2026-10-29: the topic now also feeds OSNOVA's Mind,
# which wakes people on what changed, and an hour is too late for that. The
# reconciler keeps a quiet run as cheap as before.
export SCHEDULE="${SCHEDULE:-*/15 * * * *}"
export TIMEZONE="${TIMEZONE:-Etc/UTC}"

# --- identity ----------------------------------------------------------------
# `-sync`, not `-reader`. It reads Jira, but it also diffs, writes the graph and
# announces the change — most of a pipeline, not a read. The dictionary is
# sync (deterministic) and agent (intelligent); what separates them is whether
# they can be talked into something else, not where they sit in the flow.
export READER_SA="${READER_SA:-jira-sync}"
export READER_SA_EMAIL="${READER_SA}@${PROJECT}.iam.gserviceaccount.com"
export SCHEDULER_SA="${SCHEDULER_SA:-jira-sync-scheduler}"
export SCHEDULER_SA_EMAIL="${SCHEDULER_SA}@${PROJECT}.iam.gserviceaccount.com"

# --- secrets -----------------------------------------------------------------
export JIRA_KEY_SECRET_ID="${JIRA_KEY_SECRET_ID:-jira-api-key}"

# --- images ------------------------------------------------------------------
export REPO_NAME="${REPO_NAME:-osnova}"
export JOB="${JOB:-jira-sync}"
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO_NAME}/${JOB}"


# `${PROJECT:-…}` lets an inherited value win, which is the point when you mean
# it and a hazard when you do not: running two components' deploys in one shell
# silently pointed this one at the other's project, and the first sign was a
# service account "not existing" in a project it was never in. Overriding stays
# possible; doing it by accident now says so.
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

# IAM is eventually consistent: a service account created a moment ago is not
# yet visible to add-iam-policy-binding, which fails with "does not exist" — an
# error that reads as a typo rather than as a race. Retry rather than hand the
# operator a misleading message.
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
