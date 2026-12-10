# google-reader

Google Workspace ingest for OSNOVA's Mind: **Gmail** and **Google Calendar**,
for the mailboxes in scope.

Reads messages from Workspace mailboxes in scope and publishes normalized
records to a Pub/Sub topic in a separate project (`message-ingested` in
`example-topics`), which osnova-connector receives by push and sends to Mind.
Reads the same mailboxes' primary calendars and publishes their changes to a
second topic ([Calendar](#calendar)).

Renamed from the email reader on 2026-10-30. The code was renamed; the
deployed resources were not (`mailgraph-ingest`, `mail-reader@`,
`message-ingested`, the `mailgraph-*` jobs) — the full mapping is

**Body access is controlled by one flag, `INCLUDE_BODIES`**, and it is the
highest-consequence setting in the system:

| | `false` (default) | `true` (currently deployed) |
|---|---|---|
| Scope | `gmail.metadata` | `gmail.readonly` |
| Bodies | **not obtainable by the credential** | read, quote-stripped, published |
| `q` search | forbidden by Google | available |
| Compromise yields | headers and labels only | full message content |

Body access is on because claim and commitment extraction needs the sentence
that contains the claim — metadata alone cannot tell you that someone promised
something. That is a deliberate trade, not a default: it changes the DPIA, the
staff notice, and the blast radius all at once.

**Attachment content is never read** in either mode. Only filenames, MIME types
and sizes are recorded; `messages.attachments.get` is not called anywhere. Note
that attachment metadata needs `format=full`, so `INCLUDE_BODIES=false` loses
attachment information entirely, not just bodies.

## Thread context

Each record carries the thread's **earlier** messages inline
(`INCLUDE_THREAD_CONTEXT`, requires `INCLUDE_BODIES`). A message whose whole
payload is "Yes, I confirm" cannot be interpreted alone, and the graph holds no
bodies to reconstruct the question from — so the context has to travel with the
record. Two separate fields, deliberately:

| field | role |
|---|---|
| `body_text` | this message's new content — the **citation** target |
| `thread_context[]` | the earlier messages, oldest first — the **processing** context |

Over the 8 MiB publish ceiling, `thread_context` is shed **before** `body_text`:
the context is reconstructible from sibling records, the body is not.

Quoted-reply stripping is what makes this affordable — each message contributes
only its own new text, so a thread costs O(N) characters and concatenating
siblings yields every sentence exactly once. Payloads over
`COMPRESS_ABOVE_BYTES` are gzipped with a `content_encoding` Pub/Sub attribute

**This is the setting that reads pre-go-live mail** — a reply pulls its parents
from whenever they were sent. See the Retention section and

`EXCLUDED_EMAIL_PARTICIPANTS` reads a reply's parents too, headers only and with
context off as well, to decide what not to publish; none of it is published.

## Labels by name

Each record carries `label_ids` and, in the same order, `label_names`
A user label's id is per mailbox
(`Label_7` means something different in every mailbox), so consumers act on the
name: OSNOVA's Mind never takes a thread labelled `Private` or `Private/…`.
Names come from `users.labels.list`, cached per mailbox for ten minutes, with no
scope beyond the one already granted; a message whose labels can't be named is
retried rather than published without them.

## Calendar

Each in-scope mailbox's **primary calendar**, read with the same keyless
impersonation as Gmail and the scope `calendar.readonly`. Every 5
minutes (`POST /cron/calendar-sync`): an incremental sync from the stored
`syncToken`, then the "starting soon" window. Records go to `calendar-ingested`
in the graph project (gzip above the threshold, as for mail).

This is the **only** component that reads Google Calendar. It
publishes every fact change; each consumer filters:

| Consumer (subscription) | Takes |
|---|---|
| osnova-connector → Mind (`calendar-ingested-osnova`) | `created`, `moved`, `cancelled`, `attendees`, `description`, `starting_soon`; never a `past` record |

| | |
|---|---|
| Read | **all** events, solo blocks included, from go-live forward: the first sync of a mailbox lists from *now* and announces nothing; it publishes one `baseline` per meeting not yet known, for the graph |
| Never sent | visibility `private`/`confidential`; `outOfOffice`, `focusTime`, `workingLocation`. Private in one mailbox = private everywhere, for good |
| `kind` | `created`, `moved`, `cancelled`, `attendees`, `description`, `starting_soon`; for the graph also `retitled`, `responses` (an RSVP), `organizer`, `baseline` |
| Already over | a change to a meeting that has ended is published with `past: true` (the graph mirrors what happened); its snapshot is kept beside the live one, so Mind's baseline is untouched |
| Once per change | keyed by iCalUID (+ original start for one changed occurrence), compared with one shared snapshot — eight attendees, one record |
| Recurring | a series is one event; an occurrence is a record only when it really changed |
| Starting soon | once per meeting, ~30 min before; a series' occurrence only with an external attendee or when moved off its slot |
| 410 Gone | a full listing compared with the snapshots: nothing lost, nothing repeated |

Record (`CalendarRecord` in `models.py`): kind, version, key / key_hash /
ical_uid / series_hash, the Google `event_id` (and `recurring_event_id` for one
changed occurrence), `past`, title, start/end with time zone, previous start/end
(moves), organizer, attendees (email, name, response), added/removed, rooms,
location, conference link, description as text, the owner's `html_link`, the
mailbox it was read from. Pub/Sub attributes carry `kind`, `event_key`,
`series_key`, `version` — never content.

**DPIA note.** With this lane, calendar content is processed: meeting titles,
times, attendee addresses, names and RSVPs (internal and external — clients,
candidates, vendors), locations, video links and agenda text, and it reaches
OSNOVA's Mind through osnova-connector. Private/confidential events and
availability blocks are filtered in the reader and again in the connector; Mind
has no privacy screen: it keeps up to 1,500 characters of every other event (the
text, else its summary), readable across the organization. The DPIA, the
staff notice and the third-party notice must say so before `CALENDAR_ENABLED`
is deployed as `true` (the default in `deploy/env.sh`).

## Identity: the same email in several mailboxes

`gmail_id` and `thread_id` are **both per-mailbox** — Gmail gives the same email
a different id in every recipient's copy. With six mailboxes monitored, one
internal mail arrives on the queue up to six times.

| key | answers |
|---|---|
| `rfc822_message_id` | "is this the same email?" — a header, identical everywhere |
| `thread_key` | "same conversation?" — root of the `References` chain, also a header |
| `(mailbox, thread_id)` | "how do I open it in Gmail?" — the route back to the source |

Both are published as Pub/Sub attributes as well as record fields, so a consumer
can collapse duplicates without decompressing the payload. The consumer keeps one
`Email` node per `rfc822_message_id` and processes a thread once per watermark; its uniqueness constraint is what makes the
MERGE atomic, which is the part that is easy to get wrong.

## Two invariants

**1. No service account key exists.** Mailbox access is minted per-request via
IAM Credentials `signJwt`. Google's domain-wide delegation guidance: *"Using
service account keys is not necessary to perform domain-wide delegation. Use the
signJwt API instead."* Consequences worth having:

- There is no credential to leak — no JSON in a secret manager, a CI variable,
  or someone's laptop.
- Every mailbox access is an IAM event in Cloud Audit Logs, with caller and
  impersonated subject. That is the "who read whose mailbox, when" trail the
  DPIA relies on.
- `iam.disableServiceAccountKeyCreation` is enforced on the project, so a key
  cannot be created even by a future well-meaning engineer.

**2. No write-capable scope is ever requested.** Neither
`https://mail.google.com/` nor `gmail.modify` appears anywhere — those grant
write and **delete** on every mailbox in scope, and this is a read pipeline.
`99_verify.sh` fails the build if either shows up.

In metadata mode the `q` search parameter is forbidden by Google, which is why
the recovery path can page newest-first and diff ids rather than filtering by
date. That path still works in body mode; `q` is used as an optimisation when
available — see `ingest.py`.

## Architecture

```
┌─ example-mail-ingest ───────────────┐   ┌─ example-topics ───────────────────┐
│                                    │   │                                     │
│  Gmail ──► Cloud Run ──────────────┼──►│ Pub/Sub ──► enricher ──► graph       │
│  Calendar  (mailgraph-runner@)     │   │ message-ingested, calendar-ingested │
│               ├─ signJwt as        │   │                                     │
│               │  mail-reader@      │   │ graph-enricher@                     │
│               │  (0 keys)          │   │   subscribe only, no Gmail access   │
│               ├─ Vertex embed      │   │                                     │
│               │  (example-sync)     │   │ the graph VM and the MCP live here  │
│               └─ Firestore state   │   │ too — the topic sits beside them    │
│  gmail-changes topic ◄── Google    │   │                                     │
└────────────────────────────────────┘   └─────────────────────────────────────┘
```

Neither identity can both read mailboxes and write the graph. Compromise the
enricher → no mailbox access. Compromise the runner → no graph write.

The topic moved out of a dedicated seam project into `example-topics` beside the
graph. That property survives the move because it was never the
extra project doing the work: the runner holds one resource-scoped
`roles/pubsub.publisher` on one topic and no project-level role in
`example-topics` at all. `example-mail-ingest` stays separate, permanently,
because it holds the domain-wide-delegated Gmail credential.

## Triggers

| Trigger | Schedule | Endpoint |
|---|---|---|
| Gmail push (Pub/Sub) | event | `POST /push` |
| Watch renewal | daily 03:00 | `POST /cron/watch-renew` |
| Directory sync | daily 04:00 | `POST /cron/directory-sync` |
| Reconcile sweep | weekly Sun 05:00 | `POST /cron/reconcile-sweep` |
| Freshness check | hourly | `POST /cron/freshness-check` |
| Calendar sync + starting soon | every 5 min | `POST /cron/calendar-sync` |
| Manual backfill | on demand | `POST /admin/backfill` |

The push payload carries only `{emailAddress, historyId}` — never the message.
It is a "something changed, go look" ping.

## The two failure modes this is built around

**`watch` expires in ~7 days and tells you nothing.** Gmail stops publishing;
no error, no callback, nothing fails. The service stays green while a mailbox
silently stops flowing. Two defences: daily idempotent renewal, and — the real
safety net — an hourly freshness check that alerts on *absence of push*, since
monitoring that asks "are we erroring?" will never see this.

That absence-based detector has its own hole: if the freshness check itself
stops running, it emits zero stale events and the alert stays quiet forever —
silence being indistinguishable from health. So the check emits a heartbeat on
every run and a **metric-absence alert watches the watchdog**. Without that
third policy, a dead scheduler job looks exactly like a healthy fleet.

**`historyId` ages out of Gmail's change-log window.** Returns 404 and the delta
is gone. This is routine, not exceptional: any outage longer than a day triggers
it, and *quiet* mailboxes are the vulnerable ones because nothing ever advances
their checkpoint. Handled automatically — `resync_total` is a metric, not a page,
and the delta path advances the checkpoint even when nothing changed, which is
what stops quiet mailboxes ageing out in the first place.

## Layout

```
src/google_reader/
  auth.py        keyless signJwt impersonation — the security crux
  gmail.py       async Gmail REST client, scope-gated by config
  gcalendar.py   async Calendar REST client (syncToken, upcoming window)
  calendar_events.py  selection, identity, snapshots and diffs — pure
  calendar_sync.py    per-mailbox calendar sync and "starting soon"
  calendar_state.py   Firestore: syncTokens, snapshots, reminder markers
  bodies.py      MIME walking, quoted-reply stripping, size bounding
  ingest.py      delta sync + both recovery paths
  watch.py       registration, renewal, freshness detection
  directory.py   discovery: new accounts, departures, scope decisions
  models.py      the record contract — the only fields the graph ever sees
  threads.py     assembling a thread's prior messages into record context
  state.py       per-mailbox Firestore checkpoints
  publisher.py   cross-project Pub/Sub egress
  app.py         HTTP surface

deploy/
  00_projects.sh  10_apis.sh  20_identities.sh  30_pubsub.sh
  40_deploy.sh    50_schedulers.sh
  55_alerts.sh        notification channel + 4 alert policies
  60_test_pubsub.sh   prove the queue boundary (incl. negative tests)
  99_verify.sh        security posture audit — run on a schedule

```

## Local development

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
cp .env.example .env
.venv/bin/python -m pytest -q
```

Tests need no GCP credentials — the whole ingest path runs against in-memory
fakes. Local runs against real Gmail need your ADC to hold
`roles/iam.serviceAccountTokenCreator` on `mail-reader@`.

## Deploy

```bash
./deploy/00_projects.sh && ./deploy/10_apis.sh && ./deploy/20_identities.sh
./deploy/30_pubsub.sh && ./deploy/40_deploy.sh && ./deploy/50_schedulers.sh
./deploy/55_alerts.sh
./deploy/60_test_pubsub.sh
./deploy/99_verify.sh
```

Alerts go to `ALERT_EMAIL` (the settings file); add
channels in Cloud Monitoring (the policies reference the channel by name, so
adding more does not require re-running the script).

Then a super admin adds the domain-wide delegation entry for `mail-reader@` in the
Google Admin console, with the scopes in `src/google_reader/config.py`. Nothing reads a
mailbox until then. The calendar lane needs `calendar.readonly` on that entry.

Adding the calendar lane to a running deployment: `30_pubsub.sh` (creates
`calendar-ingested`); then the subscriber — osnova-connector's `40_deploy.sh`
then `50_subscriptions.sh` — **before** `40_deploy.sh` and `50_schedulers.sh`
(creates `mailgraph-calendar-sync`): the first run publishes the baselines, and a
topic delivers only to the subscriptions it already has.

## Scoping — read this before changing config

Access is granted by **domain-wide delegation**, which cannot be scoped to an OU.
So Google does not withhold anything: **this application is the only boundary
between the credential and every mailbox in the domain.**

| Control | Config | Effect |
|---|---|---|
| Allowlist (primary) | `MONITORED_MAILBOXES` (the settings file) | a comma-separated list of mailboxes: only these addresses are read; `*`: every mailbox in the domain, new accounts included |
| Per-address veto | `EXCLUDED_MAILBOXES` | never read, whatever the allowlist says |
| OU veto | `EXCLUDED_ORG_UNITS` | never read, matches nested OUs |
| Participant exclusion | `EXCLUDED_EMAIL_PARTICIPANTS` | a message whose headers, or its thread's, name an entry (an address, or a domain and its subdomains) in From, Sender, To, Cc, Bcc or Reply-To is never extracted, embedded or published; counted as `messages_skipped` reason `excluded participant`. A failed thread fetch withholds the message until a reconcile succeeds. Headers only: a forward or an address in a body is not caught |

The allowlist gates entry; the vetoes then override it. **A deny always beats an
allow**, so a mistaken allowlist entry cannot resurrect an opted-out mailbox.

It is an allowlist rather than a denylist on purpose: forgetting an entry means
one fewer mailbox is read, not one more. With no Google-side veto behind it, the
failure direction is the whole design.

`DIRECTORY_ADMIN_EMAIL` must appear in `EXCLUDED_MAILBOXES` and must **not** be
excluded Google-side — it has to stay inside the grant or discovery fails for
everyone.

## Retention

`INITIAL_BACKFILL_DAYS=0` — **forward-only**. No date-ranged backfill: history is
never listed or searched, and the graph builds from go-live onward. Raising it is
a DPIA change, not a config tweak.

With `INCLUDE_THREAD_CONTEXT=true` the stronger claim no longer holds. The
accurate one:

> Historical mail is never searched or bulk-fetched. A message from before
> go-live is read only when it is part of a conversation that continued after
> go-live.

That is bounded by "someone replied", not by a date — but it is still a DPIA and
staff-notice change.

## Before go-live

The technical side is not the blocker. These are:

- **DPIA.** Systematic monitoring of employee communications at scale is an
  Art. 35 trigger. Notification is a transparency obligation, not a lawful
  basis — you're on legitimate interest, and the balancing test needs writing.
- **Employees cannot self-revoke** an admin-installed app. The opt-out is
  administrative (`/Excluded` OU). Do not claim otherwise in the notice.
- **Third parties** — clients, candidates, vendors — are in these mailboxes and
  have been notified by nobody. Usually the harder half.
- **Shared inboxes.** If `info@` / `sales@` are Google Groups rather than user
  accounts, they have no impersonable mailbox and will surface as
  `mailbox_unavailable`. Check which of yours are Groups before assuming
  coverage.
- **The enricher's LLM becomes a sub-processor.** Needs a DPA and a mention in
  the privacy notice.
