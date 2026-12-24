# github-reader

The webhook of the `example-github-reader` GitHub App: every delivery from one GitHub
organization (`EXPECTED_ACCOUNT`, e.g. `example-org`), verified and published to `github-ingested`, for `osnova-connector` to turn into
OSNOVA Mind events.

```
GitHub ──POST /github/events──► READER ──► Pub/Sub github-ingested ──► push github-ingested-osnova
          (public, HMAC-verified)   │           (example-topics)            │
                                    │                                        ▼
        GitHub API, as the App ◄────┘          osnova-connector (connectors/osnova, github.py)
        (members' addresses; CI runs; branch PRs)      └─► Mind: POST /v1/observe
```

**It doesn't decide what is news.** The reader is dumb and complete. It
publishes the payload byte for byte as GitHub signed it, and adds only what GitHub doesn't say:

| Field | What |
|---|---|
| `delivery`, `event` | `X-GitHub-Delivery`, `X-GitHub-Event` |
| `received_at`, `host` | when it arrived; `github.com`, the host in uids |
| `people` | every login the payload names → `{email?, name?}`: the member's address on a verified org domain (one GraphQL query paged by a hundred, refreshed every 6 hours in the background), with `LOGIN_EMAILS` applied over it |
| `ci` | for `workflow_run.completed`: `previous_conclusion` (the last run with a verdict, cancelled and skipped runs looked through; for a re-run, its previous attempt), `last_success_id` and `window_exhausted`, from the workflow's last 30 completed runs on that branch |
| `pulls` | for a push to a feature branch (not the default branch, not `HOLD_EXCEPT_BRANCHES`: main, master, stage, staging, live, production, any case): the pull requests whose head is that branch, newest first (number, state, draft, title, link, opened, merged, by whom); `null` when they can't be read in time. Absent from every other record |
| `held_seconds` | for a push that created a feature branch: how long it was held (below) |
| `commits` | for `pull_request.opened`: its first 30 commits, in a push's commit shape (`id`, `message`, `url`, `author`); `null` when they can't be read in time |
| `payload` | the delivery's body, unchanged |

Records over 64 KB go gzipped (`content_encoding: gzip`). The connector's
[github.py](../../connectors/osnova/src/osnova_connector/github.py) maps them and drops the noise.

## Per delivery

| Step | Rule |
|---|---|
| Size | over 25 MB (GitHub's cap) → 413, before and after reading |
| Signature | `X-Hub-Signature-256`, HMAC-SHA256 of the raw body with the webhook secret, compared in constant time → 401. GitHub signs no timestamp, so there is no freshness window; a replay is an event Mind already has (every event id is the fact's own) |
| `ping` | 204, nothing published |
| Account | every account the delivery names (its organization, its repository's owner, the installation's account) must be `EXPECTED_ACCOUNT`, any case → 403. A valid signature proves the App, not the organization. A delivery about no account (`github_app_authorization`) is answered and not published |
| CI context | the runs list (and, for a re-run, its previous attempt), within 4 s in all, an installation token included; on failure the record goes with `ci: null` |
| Pull requests, commits | the branch's pull requests for a push to a feature branch, a pull request's commits when it opens; one call each, within 4 s; on failure `null` |
| New branch | a push that creates a feature branch is answered 202 and held `PUSH_HOLD_SECONDS` (120) in the process, then published with `pulls` as they are by then and `held_seconds`. Claude Code pushes a branch and opens its pull request seconds later: the connector then sends the pull request's event, listing the commits, and not the push (OSNOVA-90). The hold is per instance (`HELD_MAX`, 500; past it a push goes at once); a shutdown publishes what it holds (Cloud Run's SIGTERM, 8 s), so a push held only seconds before a deploy or scale-in goes before its pull request, as two events, as before; a held publish is tried three times. A crash loses what was held: the log names each held delivery (`push held`), which can be redelivered from the App's *Advanced* page. Needs CPU outside requests (`--no-cpu-throttling`) |
| Publish | resolved before answering (except a held push, above: its failure is only logged): a failure is 503, so GitHub marks the delivery failed and it can be redelivered from the App's *Advanced* page (three days). Too large for Pub/Sub even gzipped: logged, 204 |

GitHub waits 10 seconds for an answer. Nothing here waits on the member directory: it is read in
the background and kept in the process, so `MIN_INSTANCES=1`.

## The App

Created once by an organization owner, at
`github.com/organizations/example-org/settings/apps/new`:

| Setting | Value |
|---|---|
| Name | `example-github-reader` |
| Homepage URL | this repository's URL |
| Webhook | active; URL `<service URL>/github/events` (`deploy/20_deploy.sh` prints it); a random secret (`openssl rand -hex 32`) |
| Repository permissions | Actions, Checks, Contents, Dependabot alerts, Issues, Metadata, Pull requests: **read-only** |
| Organization permissions | Members: **read-only** |
| Events | Push, Pull request, Pull request review, Pull request review comment, Issues, Issue comment, Dependabot alert, Workflow run, Release, Repository |
| Where it can be installed | Only on this account |

Then install it on that organization with **All repositories**, and put the App's id in `APP_ID`.

## Setting it up

```
./deploy/00_project.sh                  # the project example-github-reader, billing, APIs
./deploy/10_identities.sh               # the service account, two empty secrets, the topic and its one publisher
# add the webhook secret and the App's private key as secret versions (the script prints how)
# if the org restricts run.allowedIngress: allow all ingress on this project (policyAdmin);
# the deployment's policy files sit in its settings folder, policies/
./deploy/20_deploy.sh                   # build, deploy (public), print the webhook URL
./deploy/99_verify.sh                   # unsigned → 401, topic-scoped publish, push-only delivery, secrets set
(cd ../../connectors/osnova && ./deploy/50_subscriptions.sh)   # github-ingested-osnova → /push/github
```

The order matters once: create the App with its webhook **inactive** until `20_deploy.sh` has
printed the URL, then set it and activate. Deliveries before the connector's subscription exists
are published to a topic with no subscriber and are lost; that is the go-live gap, and it is
from now (no history).

## Running the tests

```
uv run --locked --extra dev python -m pytest -q
uv run --locked --extra dev ruff check .
```
