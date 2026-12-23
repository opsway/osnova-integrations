# orc-reader

ORC into **OSNOVA's Mind**: trials on OpsWay's AI key, org tokens close to expiry, ORC's
own expiring certificates, domains and keys, and task rooms that answered. Two Cloud Run jobs
from one image:

- **`orc-reader`**, every hour: it reads ORC's AI usage report and
  publishes, per organization with a trial (or on OpsWay's key with none), what ORC says about it;
  then it reads ORC's org-token expiry report and
  publishes every token in it; then ORC's expiry register, every item.
- **`orc-task-reader`**, every minute: it reads ORC's task events feed after its cursor and
  publishes every row, one per task room's ended turn ([Task rooms](#task-rooms-that-answered)).

`osnova-connector` decides what is news and tells Mind.

```
GET <ORC_BASE_URL>/api/admin/ai-usage?days=7         (platform admin's PAT)
GET <ORC_BASE_URL>/api/admin/token-expiry?days=7     (the same PAT)
GET <ORC_BASE_URL>/api/admin/expiry-register         (the same PAT)
        ↓  every row in scope, every run, no state
GET <ORC_BASE_URL>/api/admin/task-events?after=<cursor>&limit=100   (the same PAT, every minute)
        ↓  every row, the cursor in gs://<TASK_STATE_BUCKET>
topic orc-ingested (example-topics)
        ↓  push orc-ingested-osnova
osnova-connector /push/orc  →  orc.py  →  POST <MIND_URL>/v1/observe
```

ORC holds no Mind token and dials nothing: this lane polls. ORC refuses the turns OpsWay's key
would pay for once a trial is over; clients on their own key keep working. This lane makes sure
OpsWay hears of it before and when it happens.

## What Mind hears

From ORC's own figures; `trial_end.days_left` is ORC's database's count in Poland and is never
recomputed here.

| Event | When | Id (and episode) |
|---|---|---|
| `trial.ending` | `days_left == 7`, `days_left == 1` | `orc:trial:<org>:ends:<ends_on>:in:7` / `:in:1` |
| `trial.last_day` | `days_left == 0` | `orc:trial:<org>:ends:<ends_on>:in:0` |
| `trial.over` | `flags.trial_over` (the day passed or the budget ran out) | `orc:trial:<org>:over:<ends_on>:<cap>` |
| `trial.budget` | `used_usd >= 0.8 * cap_usd`, not over | `orc:trial:<org>:budget:<cap>:80` |
| `opsway_key.without_trial` | `flags.opsway_key_without_trial` | episode `orc:trial:<org>:without-trial`, id `…:<day in Poland>` |

Once a trial is over only `trial.over` is sent. The organization is the ref they all share,
sync/orc's uid `orc:<instance>:org:<uuid>` (`<instance>` the ORC host), with its tenant.

### Org tokens

An org token (`orc_`) is an environment's addon token; once it expires ORC refuses the addon.
From ORC's own `days_left` and `expired`, never recomputed:

| Event | When | Id (and episode) |
|---|---|---|
| `org_token.expiring` | `days_left <= 7` (the smallest threshold reached), then `days_left <= 1` | `orc:org-token:<token>:expires:<expires_at>:in:7` / `:in:1` |
| `org_token.expired` | `expired` | `orc:org-token:<token>:expires:<expires_at>:expired` |

"Reached", so a missed run does not lose an alert. Refs: the organization, its tenant, and the
environment `orc:<instance>:odoo-env:<uuid>`. A token that a newer one on its environment
outlives (`newer_token`) has probably been rotated: the connector's `ORC_SUPERSEDED_TOKENS`
sends its alerts at low importance (`low`, the default) or not at all (`drop`).

### ORC's own certificates, domains and keys

ORC's expiry register lists what ORC itself depends on and
when it expires; ORC gives each item a `status` against its own `warn_days` (30) and its own day
(UTC). Never recomputed here:

| Event | When | Id (and episode) |
|---|---|---|
| `orc_expiry.due` | `status` `due`: at `warn_days`, then `days_left <= 7`, then `days_left <= 1` (the smallest reached) | `orc:expiry:<item>:expires:<expires_on>:in:30` / `:in:7` / `:in:1` |
| `orc_expiry.expired` | `status` `expired` | `orc:expiry:<item>:expires:<expires_on>:expired` |
| `orc_expiry.unknown` | `status` `unknown`: it expires, and ORC has no date for it | episode `orc:expiry:<item>:unknown`, id `…:<ISO week of ORC's today>` |

`ok`, `auto` and `never` make no event. The ref is ORC's platform record,
`osnova:<OSNOVA_INSTANCE>:platform:<instance>`, the uid ORC's uptime alerts are filed under, so
the agent that looks after ORC is the one woken. A renewed item has a new `expires_on`, so its next
warnings are new ids.

### Task rooms that answered

An OSNOVA agent that opens an ORC task room on its holder's behalf (`orc_create_task` through the
holder's ORC connection) hears that the room answered the way a Jira mention reaches it: the
room's creator is *mentioned* in a Mind event, and OSNOVA's direct-ask rule wakes the agent of
theirs whose records hold the room's environment. ORC sends nothing; this lane polls. The design
is the feature's spec, `docs/features/task-events-feed/specification.md` in
`opsway/odoo-agent-gateway` (D4–D6).

**This section is the consumer's half of the contract.** ORC's half is
[ADR-126](https://github.com/opsway/odoo-agent-gateway/blob/master/docs/decisions.md) in
`opsway/odoo-agent-gateway`; there is no shared contract repository. A change to either is a
change to both, and ORC opens an issue here for any change to its row, paging or `410` rules.

**What it reads.** `GET /api/admin/task-events?after=<event id>&limit=<n>`, a platform admin's
PAT (the one the hourly job uses). The answer is `{ok, events, next_after, head}`, events in id
order, one per task room's `turn.ended`:

| field | |
|---|---|
| `id` | `orc_events.id`, a whole number: the cursor |
| `created_at` | when the turn ended (ISO-8601, UTC) |
| `outcome`, `turn_id` | from the event (`completed`, `max_turns`, `error`, `lost`, …; a UUID); either may be null |
| `trigger` | `message`, `wakeup` or `background`; null if the turn's row is gone |
| `room` | `{id, jira_issue_key}`: the raw Matrix room id (`!…:server`), and the room's Jira key or null |
| `environment` | `{id, name, organization_id, organization}` or null |
| `creator` | `{email, directory_id}` (the room's `origin_user_id`) or null |
| `origin` | `{client_id, client_name}`, the OAuth client the room was opened through, or null |

Never message text, a step's reason, the room's title or a reply's event id. Every field above
is checked on every row: a field dropped from the row, or an `id` that is not a whole number,
fails the run loudly and publishes nothing, because ORC changing it is otherwise invisible
(agents simply stop being woken).

**Paging and the cursor.** A full page (`limit` rows) answers `next_after` = its last id; a short
page, empty included, answers `next_after` = `head`. A run reads pages until one is short, at most
`TASK_PAGES` (10) of `TASK_LIMIT` (100); the rest waits for the next minute. The cursor is one
object, `gs://<TASK_STATE_BUCKET>/orc-task-reader/cursor.json`, written only after the run's
records are published, with the generation it was read at as a precondition (two overlapping runs
cannot both move it). A failed run leaves it, and the next run publishes the same rows again,
which Mind ignores (the events' ids name the turn).

- **No cursor** (the first run, or the object deleted): the run asks without `after`, gets `head`,
  saves it and publishes nothing. Turns that ended before are never sent; the agents' fallback
  timers cover them.
- **`410 cursor_expired`** (the cursor is below ORC's retention floor,
  `{error, oldest_available_after, head}`): the run logs `cursor expired: turns lost` with both
  numbers and resumes from `head`, never from the floor, which would replay up to 30 days of
  turns into Mind.
- **A cursor past `head`** (a restored ORC): ORC's short page brings it back to `head`.

**What it publishes.** Every row, as read, `kind: task_event` on `orc-ingested`: `creator: null`,
creators outside OpsWay's domains and rooms opened through other clients included. The reader
filters nothing, because a reader that filters loses rows where no later step can see they were
there. The record adds this lane's uids: the room `orc:<instance>:task:<encoded room id>` (the
Matrix id as ORC encodes it for its engine: the leading `!` dropped, the first `:` turned into
`_`), the environment `orc:<instance>:odoo-env:<id>` and its organization
`orc:<instance>:org:<uuid>`, as the token records name them.

**What Mind hears** (`connectors/osnova`, `orc.py`):

| Event | When | Id |
|---|---|---|
| `task.replied` | the creator's address is on `ORG_DOMAINS` and `origin.client_name` is in `ORC_TASK_CLIENTS` (default `Bob — personal business assistant`, OSNOVA's own client); any outcome, any trigger | `orc:task:turn:<turn_id>` (`orc:task:<instance>:event:<id>` when ORC has no `turn_id`) |

- `people`: the creator, `{uid: email:<INSTANCE>:<address>, part: "mentioned"}`. No `by`: the
  room's agent made the change, and Mind never asks a person about their own change.
- `refs`: the room, its environment, its organization and, with a Jira key, the issue
  `jira:<JIRA_SITE>:issue:<KEY>`. An agent that runs rooms on an environment adds the
  environment's uid to its records, so placement picks it.
- `t` when the turn ended; title `<environment>[, <Jira key>]: ORC's agent replied`, with the
  outcome in brackets unless `completed`; the summary names the environment, its organization,
  the trigger, the outcome and the creator, and says to read the room with `orc_read_messages`
  on the raw room id. No text from the room.
- `importance`: `ORC_TASK_IMPORTANCE` (5), so Mind spends no model call scoring it. A direct ask
  does not depend on it.
- The room's ORC organization plays no part: an OpsWay engineer's room in a client's
  organization reaches OpsWay's Mind, and a client employee's room in an OpsWay organization
  does not. Other OSNOVA instances are not routed to.

**Open questions** (the spec's, not decided here):

1. OSNOVA's one ORC client serves both a held agent's run and Bob in a person's own chat, so a
   room a person opens by asking Bob also asks, and placement may wake an agent that never
   opened it. Nothing ORC records tells the two apart yet; the client-name filter is kept.
2. The creator is matched by address, as every person in Mind is today. ORC also gives the
   directory id, carried in the summary; matching on it needs Mind's people uids keyed by it.
3. A `wakeup` turn that ends `completed` may bring no new reply. It asks for now; the summary
   says which trigger it was.

## Why it keeps no state

The hourly job keeps none (the task job keeps one cursor, above). Each id names a fact, so an hourly run that finds nothing new sends Mind ids it has already seen,
and Mind ignores an id it has seen. A threshold can
only be true on one day; `trial.over` and `trial.budget` are named by the trial's terms, so they
reach Mind once whenever they turn true, and a changed date or cap is a new event; OpsWay's key
without a trial has no end of its own, so it is reported once a day as one episode, which Mind
habituates to. No Firestore, nothing to seed, nothing to lose. At go-live Mind hears every trial
that is over or at 80 % today, once.

## Running it

```bash
cp .env.example .env     # ORC_TOKEN: a platform admin's PAT
uv run --locked --extra dev python -m pytest -q
PYTHONPATH=src uv run --locked python -m orc_reader          # orc-reader: the three reports
PYTHONPATH=src uv run --locked python -m orc_reader tasks    # orc-task-reader: the task events feed
```

`DRY_RUN=true` (the default) reads ORC and logs, per organization in scope, its id, days left and
flags, and per org token its id, its organization's id, days left, `expired` and `newer_token`,
and publishes nothing.

For the task job, `DRY_RUN=true` reads the feed and logs each event's id, outcome, trigger,
creator domain and client, and the run's counts per creator domain, client and outcome, and
publishes nothing. It keeps a cursor of its own (`…/cursor.dry-run.json`), never the live one, so
the first publishing run starts at ORC's head. Without `TASK_STATE_BUCKET` a dry run keeps the
cursor in memory (and so starts at head and reads nothing); a publishing run refuses to start.

**An ORC without trial terms** has no `trial_end` and no
`flags.trial_over`. The run then fails, naming the missing fields, rather than reading their
absence as "no trial".

**An ORC without the token report** answers it with 404. The run logs
`token report absent` as a warning, publishes the trials and succeeds (`token_report: absent` in
its counts). The expiry register is the same (`expiry_report:
absent`). Any other failure of a report fails the run, after the other reports have been
published.

## Deploy

What you provision: a platform admin's personal access token in ORC (set an expiry), as the
secret's first version. Nothing else needs a credential: the token report, the expiry
register and the task events feed have the same gate as the AI usage report, so the same token
reads all four.

```bash
./deploy/10_identity.sh   # orc-reader and orc-reader-scheduler; the secret orc-reader-token (add its value)
./deploy/20_topic.sh      # orc-ingested in example-topics, publish-only for orc-reader
# connectors/osnova: ./deploy/40_deploy.sh (for /push/orc), then ./deploy/50_subscriptions.sh
./deploy/30_build.sh      # tests, then the amd64 image
./deploy/40_deploy.sh     # the job and its hourly schedule — DRY_RUN=true first
# orc-task-reader: TASK_STATE_BUCKET in the settings (orc-reader.env) first
./deploy/50_task_state.sh # its cursor's bucket, read-write for orc-reader (bucket-scoped)
./deploy/60_task_deploy.sh # the job (--args=tasks) and its every-minute schedule — DRY_RUN=true first
```

The task job is the same image, service account, token and topic: the task events feed has the
reports' gate. It needs the connector deployed with the `task_event` handler before it publishes,
or the connector would answer its records as trials and drop them.

`40_deploy.sh` deploys `DRY_RUN` as given in the environment. Not given, it keeps
the deployed job's value, and only a first deploy (no job yet) takes `true`; it
prints which value and why. A redeploy to ship code leaves publishing as it was,
and a flip is explicit: `DRY_RUN=false ./deploy/40_deploy.sh`. A job it cannot
read refuses the deploy until `DRY_RUN` is given.


