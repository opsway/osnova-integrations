# orc-reader

ORC into **OSNOVA's Mind**: trials on OpsWay's AI key, org API tokens close to expiry, and ORC's
own expiring certificates, domains and keys. Every hour it reads ORC's AI usage report and
publishes, per organization with a trial (or on OpsWay's key with none), what ORC says about it;
then it reads ORC's org-token expiry report and
publishes every token in it; then ORC's expiry register, every item.
`osnova-connector` decides what is news and tells Mind.

```
GET <ORC_BASE_URL>/api/admin/ai-usage?days=7         (platform admin's PAT)
GET <ORC_BASE_URL>/api/admin/token-expiry?days=7     (the same PAT)
GET <ORC_BASE_URL>/api/admin/expiry-register         (the same PAT)
        ↓  every row in scope, every run, no state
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

## Why it keeps no state

Each id names a fact, so an hourly run that finds nothing new sends Mind ids it has already seen,
and Mind ignores an id it has seen. A threshold can
only be true on one day; `trial.over` and `trial.budget` are named by the trial's terms, so they
reach Mind once whenever they turn true, and a changed date or cap is a new event; OpsWay's key
without a trial has no end of its own, so it is reported once a day as one episode, which Mind
habituates to. No Firestore, nothing to seed, nothing to lose. At go-live Mind hears every trial
that is over or at 80 % today, once.

## Running it

```bash
cp .env.example .env     # ORC_TOKEN: a platform admin's PAT
uv run --extra dev python -m pytest -q
uv run python -m orc_reader
```

`DRY_RUN=true` (the default) reads ORC and logs, per organization in scope, its id, days left and
flags, and per org token its id, its organization's id, days left, `expired` and `newer_token`,
and publishes nothing.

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
secret's first version. Nothing else needs a credential: the token report and the expiry
register have the same gate as the AI usage report, so the same token reads all three.

```bash
./deploy/10_identity.sh   # orc-reader and orc-reader-scheduler; the secret orc-reader-token (add its value)
./deploy/20_topic.sh      # orc-ingested in example-topics, publish-only for orc-reader
# connectors/osnova: ./deploy/40_deploy.sh (for /push/orc), then ./deploy/50_subscriptions.sh
./deploy/30_build.sh      # tests, then the amd64 image
./deploy/40_deploy.sh     # the job and its hourly schedule — DRY_RUN=true first
```

`40_deploy.sh` deploys `DRY_RUN` as given in the environment. Not given, it keeps
the deployed job's value, and only a first deploy (no job yet) takes `true`; it
prints which value and why. A redeploy to ship code leaves publishing as it was,
and a flip is explicit: `DRY_RUN=false ./deploy/40_deploy.sh`. A job it cannot
read refuses the deploy until `DRY_RUN` is given.


