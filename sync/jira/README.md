# jira-sync

Reads Jira, diffs it against what it last published, and publishes the
difference on `jira-changed`, which osnova-connector pushes into OSNOVA's Mind
(and, for OSNOVA support tickets, into the client's own Mind).

    python -m jira_sync

`DRY_RUN=true` (the default) does everything up to and including the diff, then
reports what it would publish and touches neither the topic nor its state.

## What it publishes

One `Envelope` per record (`models.py`), on `jira-changed` in `example-topics`:

| kind | uid | Notes |
|---|---|---|
| `project` | `jira:{site}:project:{KEY}` | makes no Mind event |
| `issue` | `jira:{site}:issue:{KEY-1}` | status, assignee, priority, due date, summary… |
| `comment` | `jira:{site}:comment:{KEY-1}:{id}` | `text` (never for restricted comments), with each mention as its name (`@Sam Cho`); `issue_summary`; the record's `mentioned_uids`, the accounts it mentions |
| `change` | `jira:{site}:change:{KEY-1}:{historyId}:{assignee\|status}` | a reassignment or a status change from the issue's changelog, made since the issue was last published |
| `account` | `jira:{site}:account:{accountId}` | makes no Mind event |

A comment's and a change's envelope also carry `issue_labels`, their issue's
labels, so a subscriber knows whose OSNOVA support ticket it is

An issue's and a comment's envelope also carry `people`: each actor's account
uid → `name` and `email`, when Jira gives them.
A comment's people are its author and the accounts it mentions; a mentioned
account the run knows from nothing else goes by the name in the mention.

A deletion is an envelope with `deleted: true` and an empty record. Runs every
15 minutes (`SCHEDULE`). `ENTITIES=project,issue` skips comments entirely.

## What it remembers

`gs://example-sync-jira-state/jira-sync/state.json.gz` (`state.py`): every uid it
has published with the source's version and a tombstone flag — no summary, no
text, no person. One read and at most one write per run, saved only after every
publish is confirmed and with the generation it read as a precondition. A failed
run remembers nothing and the next one republishes the same envelopes; Mind keys
a Jira event by a digest of what it says, so a repeat is one event.

**First run with no state** (the cutover from the graph): the lane is remembered
as it stands and only issues updated in the last `BASELINE_LOOKBACK_MINUTES`
(120) are published, which covers the gap since the last graph-diffed run.

## No cursor

Ask Jira what it has, read what was last published, send the difference. The
state holds the source's own version of each record, so there is no clock to
skew and a record that failed to publish is a difference again next run.

Jira projects carry no modification timestamp, so a project's version is a
digest of the fields this sync stores.

Every search names its projects, because Jira refuses an unbounded query
Projects are read even when only issues are synced.

## More than one Atlassian site

`JIRA_URLS` adds tenants to this job, comma-separated. There is deliberately no
second job: the state is lane-wide, so a job reading one tenant and diffing
against it would see the other tenant's records as deletions. Projections from
every site are combined before the diff, which is what keeps that from happening.


The credential does not change: an Atlassian API token belongs to an account, not
a tenant, so a second site needs the account invited to it and nothing else.

A site that fails to authenticate is skipped, logged at `error`, and left out of
the diff — never read as an empty tenant. Records from any site not read this run
are reported as `foreign`, never `gone`.

## Configuration

See [.env.example](.env.example). `JIRA_URL` is required and is not derivable
from the token.

`40_deploy.sh` deploys `DRY_RUN` as given in the environment. Not given, it keeps
the deployed job's value, and only a first deploy (no job yet) takes `true`; it
prints which value and why. A redeploy to ship code leaves publishing as it was,
and a flip is explicit: `DRY_RUN=false ./deploy/40_deploy.sh`. A job it cannot
read refuses the deploy until `DRY_RUN` is given.
