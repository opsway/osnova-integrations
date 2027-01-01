# osnova-integrations

OpsWay's **integrations** for [OSNOVA](https://app.os-nova.ai): the readers, syncs
and the connector that feed OSNOVA's Mind (its shared memory) from the systems a
company runs on. OSNOVA offers one ingest API for this; everything that reads a
source and turns it into Mind events lives here.

Licensed under the [Apache License 2.0](LICENSE).

## The path into Mind

```
readers/google ─► message-ingested  ─► push message-ingested-osnova  ─┐
readers/google ─► calendar-ingested ─► push calendar-ingested-osnova ─┤
sync/jira      ─► jira-changed      ─► push jira-changed-osnova      ─┤
sync/grain     ─► grain-ingested    ─► push grain-ingested-osnova    ─┼─► connectors/osnova ─► Mind /v1/observe
readers/github ─► github-ingested   ─► push github-ingested-osnova   ─┤
readers/orc    ─► orc-ingested      ─► push orc-ingested-osnova      ─┘

sync/jira      ─► jira-changed      ─► push jira-changed-support ─► connectors/osnova ─► each client's own Mind

readers/mail   ─► each company's own Mind /v1/observe
```

Every reader and sync but `readers/mail` runs on Google Cloud (Cloud Run services and jobs) and
publishes to a Pub/Sub topic. Each topic has one publisher (its reader) and is
delivered by push only, to the connector, which turns records into Mind events. `readers/mail` receives each
email on Cloudflare and sends its event itself: the sending mail server is its queue.

| Directory | What | Runs as |
|---|---|---|
| [`readers/google`](readers/google/README.md) | Gmail and Calendar, through domain-wide delegation | Cloud Run service |
| [`readers/github`](readers/github/README.md) | A GitHub App's webhook | Cloud Run service |
| [`readers/orc`](readers/orc/README.md) | ORC's trials, org tokens and expiry register; task rooms that answered | Cloud Run jobs (hourly, and every minute) |
| [`readers/mail`](readers/mail/README.md) | Emails people and their call recorders send to a person's own address | Cloudflare Email Worker |
| [`sync/jira`](sync/jira/README.md) | Jira projects, issues, comments; diffs against its own state | Cloud Run job |
| [`sync/grain`](sync/grain/README.md) | Grain recordings: summary and action items, never the transcript | Cloud Run job |
| [`connectors/osnova`](connectors/osnova/README.md) | Turns the streams into Mind events; support tickets into the client's own Mind | Cloud Run service |
| [`infra/`](infra) | `settings.sh`, which reads the deployment's settings | — |

Each package's README says what it reads, what it publishes and how it deploys.

## Deploying

The code holds no deployment's values. Each package's `deploy/env.sh` reads them
from a settings folder outside this repository (`infra/settings.sh`):

```
${OSNOVA_INTEGRATIONS_SETTINGS:-<this repo>/../osnova-integrations-deployment/settings}
  common.env              optional, read first: ORG_ID, BILLING_ACCOUNT, REGION, TOPIC_PROJECT
  google-reader.env       readers/google
  github-reader.env       readers/github
  orc-reader.env          readers/orc
  mail-reader.env         readers/mail
  jira-sync.env           sync/jira
  grain-sync.env          sync/grain
  osnova-connector.env    connectors/osnova
  osnova-connector-<name>.env  connectors/osnova, a second deployment (CONNECTOR=<name>)
```

[`settings.example/`](settings.example) has every key with example values: copy
it, fill it in, and either keep it next to this checkout as
`../osnova-integrations-deployment/settings` or point `OSNOVA_INTEGRATIONS_SETTINGS`
at it. A deploy script stops and names the file, or the keys, it is missing.

The files are plain `KEY=value` lines sourced by bash. They hold no secrets: a
token lives in Secret Manager and a settings file names its secret at most. Values
that are data rather than infrastructure (grain-sync's `NOT_PEOPLE`, the
connector's `SUPPORT_INSTANCES`) reach the running service as environment
variables the deploy sets. Per-run switches stay in the environment, not in the
settings: `DRY_RUN=false ./deploy/40_deploy.sh`.

## Working on it

Each package but `readers/mail`, which is npm's (its README), is its own `uv` project with its own `uv.lock`, which its image, CI and
local runs all install from. Inside a package:

```sh
uv run --locked --extra dev python -m pytest -q
uv run --locked --extra dev ruff check .
```

After changing a dependency in `pyproject.toml`, run `uv lock` there and commit both
files: `--locked`, in CI and in each Dockerfile, fails when they don't match. Dependabot
looks for newer versions every weekday (`.github/dependabot.yml`), and its patch and minor updates
merge by themselves once the tests pass (`.github/workflows/dependabot-merge.yml`), but
`readers/mail`'s wait for a person.

[`.github/actions/image-advisories`](.github/actions/image-advisories/action.yml) compares the
container images a repository pins with their published security advisories and keeps one issue
labelled `security` per product that needs an update. Here it reads every Dockerfile, daily; another
repository uses it by its commit, on its own files.

That is what `.github/workflows/integrations.yml` runs on every pull request. No
suite needs credentials: every one uses fakes and fixtures. Every component
deploys with numbered scripts in its `deploy/` directory; `readers/google`,
`readers/github`, `sync/jira` and `sync/grain` end with a fail-closed
`99_verify.sh`.
