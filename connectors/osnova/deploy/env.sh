#!/usr/bin/env bash
# Shared configuration for the OSNOVA connector's deploy scripts. Source, don't run.

set -euo pipefail

c_step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
c_ok() { printf '\033[32m  ok\033[0m   %s\n' "$*"; }
c_err() { printf '\033[31m  err\033[0m  %s\n' "$*" >&2; }

# Which deployment. Unset: OpsWay's own, osnova-connector, from osnova-connector.env. Named
# (CONNECTOR=vooha): a second deployment, for another OSNOVA instance, from its own settings file
# (osnova-connector-vooha.env), with every name it owns in GCP its own (connector_names below:
# osnova-connector-vooha, message-ingested-osnova-vooha, …), so it never touches the first's.
# It must list its people (MAILBOXES) and its streams (STREAMS).
export CONNECTOR="${CONNECTOR:-}"
if [[ -n "$CONNECTOR" ]]; then
  [[ "$CONNECTOR" =~ ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ ]] \
    || { c_err "CONNECTOR=$CONNECTOR: lower-case letters, digits and single dashes"; exit 1; }
  SUFFIX="-${CONNECTOR}"
else
  SUFFIX=""
fi
export DEPLOYMENT="osnova-connector${SUFFIX}"

# The deployment's values (settings.example/osnova-connector.env, osnova-connector-vooha.env,
# infra/settings.sh). The streams every deployment can take, as the service names them
# (src/osnova_connector/allowlist.py, STREAMS).
ALL_STREAMS="email,jira,calendar,grain,github,orc,jira-support"
# Only the streams whose records are some person's can be limited to a list of people.
PERSONAL_STREAMS="email,calendar,grain"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
if [[ -n "$CONNECTOR" ]]; then
  # A second deployment sends a few people's records, never support tickets or ORC's.
  unset SUPPORT_INSTANCES ORC_TASK_CLIENTS COMMENTING_APP GREEN_WORKFLOWS
  load_settings "$DEPLOYMENT" PROJECT REGION MIND_URL INSTANCE JIRA_SITE ORG_DOMAINS \
    MAILBOXES STREAMS
else
  # OpsWay's own: everyone (MAILBOXES empty) and every stream, unless its file says otherwise.
  unset MAILBOXES STREAMS
  load_settings osnova-connector PROJECT REGION MIND_URL INSTANCE JIRA_SITE ORG_DOMAINS \
    SUPPORT_INSTANCES ORC_TASK_CLIENTS 'COMMENTING_APP?' 'GREEN_WORKFLOWS?'
fi
export SUPPORT_INSTANCES="${SUPPORT_INSTANCES:-}" ORC_TASK_CLIENTS="${ORC_TASK_CLIENTS:-}"
export COMMENTING_APP="${COMMENTING_APP:-}" GREEN_WORKFLOWS="${GREEN_WORKFLOWS:-}"
export MAILBOXES="${MAILBOXES:-}" STREAMS="${STREAMS:-$ALL_STREAMS}"
STREAMS="${STREAMS// /}"

# PROJECT: where it runs, beside the topics it reads.
# REGION: EU, as every reader: the records carry EU employees' email and work.
# MAILBOXES: the people a deployment for another instance sends the records of, comma-separated
# addresses (the service checks each); empty, everyone. STREAMS: the streams it subscribes to and
# the service takes, comma-separated, from ALL_STREAMS.

# streams_has <stream>: STREAMS names it.
streams_has() { [[ ",${STREAMS}," == *",$1,"* ]]; }

for stream in ${STREAMS//,/ }; do
  [[ ",${ALL_STREAMS}," == *",${stream},"* ]] \
    || { c_err "STREAMS: $stream is not one of $ALL_STREAMS"; exit 1; }
  if [[ -n "${MAILBOXES// /}" && ",${PERSONAL_STREAMS}," != *",${stream},"* ]]; then
    c_err "STREAMS: $stream with MAILBOXES set: a list of people takes only $PERSONAL_STREAMS"
    exit 1
  fi
done
if [[ -n "$CONNECTOR" && -z "${MAILBOXES// /}" ]]; then
  c_err "$DEPLOYMENT: MAILBOXES is empty: a second deployment sends only its listed people's records"
  exit 1
fi
if [[ -n "${MAILBOXES// /}" && -n "${SUPPORT_INSTANCES// /}" ]]; then
  c_err "MAILBOXES and SUPPORT_INSTANCES can't both be set (the service refuses to start)"
  exit 1
fi

# Every name a deployment owns in GCP, as "<variable> <name>", for a suffix ("" is OpsWay's own,
# "-vooha" a second deployment's). Each may be overridden by its variable in the environment.
#   SERVICE_NAME, REPO_NAME  the Cloud Run service and its image's Artifact Registry repo
#   RUNNER_SA   its own identity: it reads nothing in GCP but its secret; it holds no key
#   PUSH_SA     the identity Pub/Sub signs its pushes as (OIDC); the service checks it
#   TOKEN_SECRET  the deployment's Mind token (mind_<sig>, no organization in it), in Secret
#               Manager; an operator adds its version (20_secret.sh). A second deployment's is
#               its own instance's Mind token
#   *_SUB, *_DEAD  its push subscription on each topic, and that one's dead-letter topic
connector_names() {
  local x="$1"
  cat <<NAMES
SERVICE_NAME osnova-connector${x}
REPO_NAME osnova-connector${x}
RUNNER_SA osnova-connector${x}
PUSH_SA osnova-connector${x}-pusher
TOKEN_SECRET osnova-mind-token${x}
EMAIL_SUB message-ingested-osnova${x}
EMAIL_DEAD message-ingested-osnova${x}-dead
JIRA_SUB jira-changed-osnova${x}
JIRA_DEAD jira-changed-osnova${x}-dead
CALENDAR_SUB calendar-ingested-osnova${x}
CALENDAR_DEAD calendar-ingested-osnova${x}-dead
GRAIN_SUB grain-ingested-osnova${x}
GRAIN_DEAD grain-ingested-osnova${x}-dead
GITHUB_SUB github-ingested-osnova${x}
GITHUB_DEAD github-ingested-osnova${x}-dead
ORC_SUB orc-ingested-osnova${x}
ORC_DEAD orc-ingested-osnova${x}-dead
SUPPORT_SUB jira-changed-support${x}
SUPPORT_DEAD jira-changed-support${x}-dead
NAMES
}
while read -r variable name; do
  export "${variable}=${!variable:-$name}"
done < <(connector_names "$SUFFIX")
if [[ -n "$CONNECTOR" ]]; then
  # A name left over in the shell from OpsWay's deployment would point this one at its resources.
  while read -r variable name; do
    [[ "${!variable}" != "$name" ]] \
      || { c_err "$variable=$name is OpsWay's own deployment's: unset it for $DEPLOYMENT"; exit 1; }
  done < <(connector_names "")
fi
for variable in RUNNER_SA PUSH_SA; do
  # A service account's id: 6 to 30 characters (a long CONNECTOR name runs past it).
  name="${!variable}"
  (( ${#name} >= 6 && ${#name} <= 30 )) \
    || { c_err "$variable=$name is not 6 to 30 characters: set $variable"; exit 1; }
done

export IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO_NAME}/${SERVICE_NAME}"
export RUNNER_SA_EMAIL="${RUNNER_SA}@${PROJECT}.iam.gserviceaccount.com"
export PUSH_SA_EMAIL="${PUSH_SA}@${PROJECT}.iam.gserviceaccount.com"

# MIND_URL: OSNOVA's Mind ingest. Mind serves one organization, so the organization is in
# neither the path nor the token.
# INSTANCE: the organization's instance in uids (email:<instance>:<address>).

# The topics it subscribes to (readers/google publishes message-ingested and calendar-ingested,
# sync/jira publishes jira-changed, sync/grain publishes grain-ingested, readers/github publishes
# github-ingested, readers/orc publishes orc-ingested).
export EMAIL_TOPIC="${EMAIL_TOPIC:-message-ingested}"
export JIRA_TOPIC="${JIRA_TOPIC:-jira-changed}"
# Calendar changes and "starting soon". This connector is the topic's
# only consumer since the graph's calendar lane was retired.
export CALENDAR_TOPIC="${CALENDAR_TOPIC:-calendar-ingested}"
# Grain recordings: recorded, and Grain's notes (sync/grain publishes grain-ingested, repo
# `grain-changed`, which carried transcripts for the graph's agents, is retired.
export GRAIN_TOPIC="${GRAIN_TOPIC:-grain-ingested}"
# GitHub: every webhook delivery of the example-github-reader App (readers/github publishes
# github-ingested). This connector decides what is news.
export GITHUB_TOPIC="${GITHUB_TOPIC:-github-ingested}"
# ORC: each organization with a trial on OpsWay's AI key, and each org token close to expiry,
# every hour, and each task room's ended turn, every minute (readers/orc publishes orc-ingested). This connector decides
# what is news.
export ORC_TOPIC="${ORC_TOPIC:-orc-ingested}"
# An org token a newer one on the same environment outlives: "low" sends its alerts at
# low importance, "drop" sends none.
export ORC_SUPERSEDED_TOKENS="${ORC_SUPERSEDED_TOKENS:-low}"
# ORC task rooms that answered (readers/orc's orc-task-reader, every minute): ORC_TASK_CLIENTS,
# from the settings, the OAuth client names whose rooms ask their creator, comma-separated
# (OSNOVA core's own client); and the importance the event is sent with.
export ORC_TASK_IMPORTANCE="${ORC_TASK_IMPORTANCE:-5}"
# OSNOVA support tickets to each client's own Mind: a second push subscription on
# jira-changed, with its own dead letters, so a client's Mind being down never holds up
# jira-changed-osnova. Filtered to project SUPPORT_PROJECT's issues, comments and changes on
# JIRA_SITE (by the `uid` attribute jira-sync publishes); the connector decides by the labels.
export SUPPORT_PROJECT="${SUPPORT_PROJECT:-OSNOVA}"
# The clients, comma-separated, each <key>:<domain>:<secret>: the instance key (a ticket's label
# is osnova-<key>), its OSNOVA's host, and the Secret Manager secret holding its Mind token
# (20_secret.sh makes it, a person adds its value). Never INSTANCE: its own Mind has every issue
# through jira-changed-osnova, and the service refuses to start with it here.
# JIRA_SITE: the Jira site a cited key is minted on (jira:<site>:issue:<KEY>).
# ORG_DOMAINS: the domains a commit author's address must be on to be a person by address.
# Comma-separated. Both from the settings.
# COMMENTING_APP: the GitHub App whose comments are news, by its name; may be empty.
# GREEN_WORKFLOWS: the GitHub workflows whose every green run is news, comma-separated, each
# <owner>/<repository>/<file in .github/workflows>; may be empty.

# Each support client as "<key> <secret> <variable>": the variable is the one the service reads
# its token from (src/osnova_connector/support.py, token_env).
support_clients() {
  local entry key domain secret
  local -a entries
  [[ -n "${SUPPORT_INSTANCES// /}" ]] || return 0
  IFS=',' read -ra entries <<< "$SUPPORT_INSTANCES"
  for entry in "${entries[@]}"; do
    entry="${entry// /}"
    [[ -n "$entry" ]] || continue
    IFS=':' read -r key domain secret <<< "$entry"
    echo "$key $secret SUPPORT_MIND_TOKEN_$(tr 'a-z-' 'A-Z_' <<< "$key")"
  done
}

require_gcloud() {
  gcloud auth print-access-token >/dev/null 2>&1 || { c_err "gcloud isn't signed in: run gcloud auth login"; exit 1; }
}
service_url() {
  gcloud run services describe "$SERVICE_NAME" --project="$PROJECT" --region="$REGION" --format='value(status.url)'
}
