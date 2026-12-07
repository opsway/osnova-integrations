#!/usr/bin/env bash
# Shared configuration. Source, don't run.
set -euo pipefail

# The deployment's values (settings.example/orc-reader.env, infra/settings.sh).
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
load_settings orc-reader PROJECT TOPIC_PROJECT REGION ORC_BASE_URL ORC_INSTANCE? OSNOVA_INSTANCE

# --- projects ----------------------------------------------------------------
# PROJECT: the project every source sync shares. Secret access is bound per
# secret, never at project level, so this job cannot read another lane's token, nor they its.
# TOPIC_PROJECT: where the readers' topics live and osnova-connector subscribes.

# --- ORC ---------------------------------------------------------------------
# ORC_BASE_URL: the ORC this job reads.
# ORC_INSTANCE: part of every uid this reader names (orc:<instance>:org:<uuid>). Empty: the host
# of ORC_BASE_URL, which is what sync/orc minted. Changing it after go-live forks every
# organization.
#
# OSNOVA_INSTANCE: the OSNOVA instance ORC's platform record belongs to
# (osnova:<OSNOVA_INSTANCE>:platform:<ORC_INSTANCE>, the uid ORC's uptime alerts are filed under).

# --- destination -------------------------------------------------------------
# The hourly job: a record per organization in scope, per org token and per expiry item, every
# run. The task job: a record per task room's ended turn, every minute.
export INGESTED_TOPIC="${INGESTED_TOPIC:-orc-ingested}"
# The connector's push subscription (connectors/osnova/deploy/50_subscriptions.sh). 40_deploy.sh
# refuses to deploy until it exists: a topic with no subscription discards what it is given.
export INGESTED_SUB="${INGESTED_SUB:-orc-ingested-osnova}"
# Opt-in publishing: the first deploy reads ORC and reports, and publishes nothing.
# Given in the environment (DRY_RUN=false ./deploy/40_deploy.sh), it is deployed as
# given. Not given, 40_deploy.sh keeps the deployed job's value, and only a first
# deploy takes the default below (resolve_dry_run): a redeploy to ship code never
# changes whether the lane publishes. On 2026-12-03 a bare redeploy put jira-sync
# back on true and OpsWay's Jira feed went quiet for an hour.
DRY_RUN_GIVEN="${DRY_RUN:+yes}"
export DRY_RUN="${DRY_RUN:-true}"

# --- schedule ----------------------------------------------------------------
# Hourly, at :25 in Poland. ORC's day turns at midnight there, so the 00:25 run is the first to
# see the new day's count; a budget can run out at any hour, and the Account Manager should
# hear of it the same day.
export SCHEDULE="${SCHEDULE:-25 * * * *}"
export TIMEZONE="${TIMEZONE:-Europe/Warsaw}"

# --- the task job: orc-task-reader -------------------------------------------
# The same image, package, token and topic, its own Cloud Run job (--args=tasks): ORC's task
# events feed (ADR-126), every minute, Cloud Scheduler's smallest step. It keeps one cursor in a
# bucket of PROJECT; only its scripts (50_task_state.sh, 60_task_deploy.sh) read the bucket's
# name from the settings (load_task_settings), so the hourly job's scripts do not need it.
export TASK_JOB="${TASK_JOB:-orc-task-reader}"
export TASK_SCHEDULE="${TASK_SCHEDULE:-* * * * *}"
export TASK_STATE_OBJECT="${TASK_STATE_OBJECT:-orc-task-reader/cursor.json}"
# Pages a run reads at most, and the events per page (ORC's maximum is 500).
export TASK_PAGES="${TASK_PAGES:-10}"
export TASK_LIMIT="${TASK_LIMIT:-100}"

# TASK_STATE_BUCKET, from the settings: a bucket name is global.
load_task_settings() {
  load_settings orc-reader TASK_STATE_BUCKET
}

# --- identity ----------------------------------------------------------------
export READER_SA="${READER_SA:-orc-reader}"
export READER_SA_EMAIL="${READER_SA}@${PROJECT}.iam.gserviceaccount.com"
export SCHEDULER_SA="${SCHEDULER_SA:-orc-reader-scheduler}"
export SCHEDULER_SA_EMAIL="${SCHEDULER_SA}@${PROJECT}.iam.gserviceaccount.com"

# --- secrets -----------------------------------------------------------------
export ORC_TOKEN_SECRET_ID="${ORC_TOKEN_SECRET_ID:-orc-reader-token}"

# --- images ------------------------------------------------------------------
export REPO_NAME="${REPO_NAME:-osnova}"
export JOB="${JOB:-orc-reader}"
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

# IAM is eventually consistent: a service account created a moment ago is not yet visible.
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
  gcloud auth print-access-token >/dev/null 2>&1 \
    || { c_err "credentials for ${who} have expired: gcloud auth login"; exit 1; }
}
