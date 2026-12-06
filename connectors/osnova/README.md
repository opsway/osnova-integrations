# osnova-connector

OpsWay's records into **OSNOVA's Mind**: an integrator's connector, outside the platform. The platform
takes normalized events (its ingest API); readers here only normalize. Mind has no privacy screen: it
keeps up to 1,500 characters of every event it is sent (the text, else its summary), readable across
the organization; what must stay private is never sent (a thread labelled Private).

```
readers/google ─► topic message-ingested  ─► push message-ingested-osnova  ─┐
readers/google ─► topic calendar-ingested ─► push calendar-ingested-osnova ─┤
sync/jira      ─► topic jira-changed      ─► push jira-changed-osnova      ─┤
sync/grain     ─► topic grain-ingested    ─► push grain-ingested-osnova    ─┤
readers/github ─► topic github-ingested   ─► push github-ingested-osnova   ─┤
readers/orc    ─► topic orc-ingested      ─► push orc-ingested-osnova      ─┤   (trials, org tokens, expiry register)
                                                                          ▼
                              osnova-connector (Cloud Run, europe-west1) ─► Mind ingest
                                                (POST <MIND_URL>/v1/observe, the deployment's token)

sync/jira      ─► topic jira-changed      ─► push jira-changed-support ─► /push/jira-support
                  (filtered: project OSNOVA's issues, comments, changes)          │
                                       labelled osnova-<key>, <key> a client ─────┤
                                                                                  ▼
                              each client's own Mind: POST https://<domain>/mind/v1/observe,
                              that client's token (SUPPORT_MIND_TOKEN_<KEY>, its own secret)
```

OSNOVA support tickets take a second subscription on `jira-changed`, with its own
dead letters, so a client's Mind being down never holds up OpsWay's stream.

`MIND_URL` is OSNOVA's front door, `https://app.os-nova.ai/mind` (the default): its one public API for readers.
Mind serves one organization, so the organization appears in neither the path nor the token
(`mind_<sig>`, one per deployment); the old `/v1/minds/<org>/observe` is going away.

## Per push

| Step | Rule |
|---|---|
| Who pushed | Pub/Sub's OIDC token: Google's signature, the push service account, the service URL as audience (Cloud Run checks at the edge too: the service is private) |
| Email | The email reader's `MessageRecord` (gzipped when large). Noise skipped (automatic senders, Jira Cloud's notifications from `jira@<site>.atlassian.net` — sync/jira sends the same change as a Jira event, due-date reminders included, whose due date Mind has from the issue — Gmail's promotions/social/forums/spam, calendar notices); a thread labelled **Private** (or `Private/…`, by `label_names`) never sent. The event: `email:<Message-ID>` (the copies in other mailboxes collapse in Mind), the subject, the email's own text and the last three messages before it, the people (`email:<instance>:<address>`), the thread (`gmail:<instance>:thread:<key>`), the mailbox |
| Jira | jira-sync's `Envelope`. An issue is an event keyed by a digest of its status, assignee, priority, due date, summary and resolution (a field shuffle re-sends the same id, which Mind ignores); a deleted issue one more; a comment with its text (`text`, never for restricted comments) keyed by its id and last edit, titled by its issue (and the issue's summary when the record carries it) and its author (and whom it mentions: `<KEY>: comment by <author>, mentioning <name>`, each in its people as `mentioned`), and carrying its project (`jira:<site>:project:<KEY>`, from the issue key) so it meets the project's other events. jira-sync's uids (`jira:<site>:issue|project|comment|account:…`), so events meet the graph's records. People as `email:<instance>:<address>` with their name when jira-sync's `people` has one, else the account uid; an issue's summary names its assignee. A reassignment (jira-sync's `change`) is `issue.assigned` or `issue.unassigned`, keyed by its changelog entry, with the new assignee, the previous one and who did it; a status change is `issue.moved`, "<KEY>: moved to <status> (was <status>)", keyed the same way, with who moved it. Projects and accounts make none; there are no worklogs |
| Calendar | google-reader's `CalendarRecord`: one per change to a meeting (created, moved, cancelled, attendees, description) and one "starting soon". The event: `gcal:<key hash>:<kind>:<version>` (the reader's idempotency key, so the same change in every attendee's calendar is one id), `source: calendar`, `type: meeting.<kind>`, a title such as "Meeting Acme kick-off moved to Wed 4 Nov 14:00" or "Acme kick-off starts in 29 min", a summary of when (in the meeting's zone), who (with RSVPs), where, the video link and the agenda; the meeting as ref `gcal:<instance>:event:<hash of iCalUID>` labelled with its title (every occurrence of a series meets the series), the people as `email:<instance>:<address>`. Private/confidential events and availability blocks (out of office, focus time, working location) are refused here too, though the reader never sends them. What the reader publishes for the graph's calendar lane is dropped: the kinds `baseline`, `retitled`, `responses`, `organizer`, and any record marked `past` — so Mind sees what it saw before the graph subscribed. Importance left to Mind |
| Grain | grain-sync's recording records (sync/grain `stream.build_record`). Two kinds become events: `recorded` (`grain:<recording id>:recorded`, dated when the call ended, so a recording first seen days later is history) and `notes` (`grain:<recording id>:notes:<notes version>`, Grain's summary or action items appearing or changing later, dated when found). `source: grain`, `type: meeting.recorded` / `meeting.notes`; titled "Recorded: <title>", "Notes from <title>" or "Notes updated: <title>"; the summary says when (UTC), who recorded it, who attended (with an address or as a label) and who was invited and not seen, the Grain link, then Grain's summary and action items. Refs: the recording by the graph's uid, `grain:<instance>:meeting:<id>`, labelled with its title, and — when Grain matched the invitation — the calendar meeting, `gcal:<instance>:event:<sha256(iCalUID)[:24]>`, unlabelled, so the recording meets the calendar's events. People as `email:<instance>:<address>` (recorder, attendee, invited). A recording Grain classifies `sensitive` is sent like any other, its summary saying so with the rules that matched ("Grain flags this meeting as sensitive: Material Financials"), readable across the organization like any other event. A `notes` record also sends each action item Grain gives a person with an address (Grain's, or the address of the meeting's person of that name; two people of one name, none) as an event of its own: `action.assigned`, `grain:<recording id>:action:<sha256(address + item)[:16]>`, "Action item for <name>: <text>", the whole meeting as its summary, the assignee as `assignee`, no `by`, the meeting's refs; for OSNOVA's direct asks. Dropped: `updated`, `deleted`, `baseline`. The record carries no transcript |
| GitHub | readers/github's records: every webhook delivery of the `example-github-reader` App as GitHub sent it, with `people` (login → work address and name) and, for a finished workflow run, `ci`. News: a push of new commits to a branch (one event per push, its subjects listed; `…:repo:<node id>:push:<branch>:<after>`), a pull request opened (its commits listed, from the reader's `commits`), reopened, ready for review, review requested, assigned, merged or closed, a review submitted, a comment (issue, pull request or review comment, with its text, keyed by its id and last edit), an issue opened, reopened, assigned or closed, a release published, a repository created, deleted, archived, unarchived, renamed, transferred or made public/private, and CI: a failure on the default branch or a pull request's branch (`ci.failed`, its `episode` named by the last green run before it, so a red stretch is one memory) and the run that turns it green (`ci.recovered`). **A push and its pull request** (OSNOVA-90), from the reader's `pulls` (a push to a branch other than the default and main/master/stage/staging/live/production): a pull request a person opened on the branch at or after the push carries the push's commits in its `pr.opened`, so the push makes no event (a push that creates a branch is held two minutes by the reader for this: Claude Code pushes, then opens its pull request seconds later; without one the push goes after the hold, dated when it was pushed); else an open pull request on the branch makes the push its `episode`, the pull request's uid `github:<host>:pull:<repo node id>#<n>` (and a ref), so each later commit is the same memory presented again and Mind's habituation lowers it. No `pulls` (main, or a lookup that failed): as before. `source: github`. Uids are sync/github's (`github:<host>:repo\|commit\|account:…`), a pull request or issue `github:<host>:pull\|issue:<repo node id>#<n>`, a cited Jira key `jira:<site>:issue:<KEY>` (`JIRA_SITE`, example). People as `email:<instance>:<address>` when the reader knew their work address or a commit's author is at an `ORG_DOMAINS` address, else `github:<host>:account:<login>`. Dropped (a bot per): what a bot sent, anything on a pull request a bot opened, a bot's comment, a push a bot sent of only bots' commits (a colleague pushing an agent's commits is news), a push with no distinct commit, a fork's push of more than 20 commits with none by anyone of ours (an upstream sync), a run a bot started off the default branch, a green run that ends nothing, every other event and action. Every repository goes, private ones included; Mind has no privacy screen |
| ORC | readers/orc's records: every hour, each organization with a trial on OpsWay's AI key (a USD cap or a last day) or OpsWay's key in use with no trial, as ORC's AI usage report gives it. News, from ORC's own figures (`trial_end.days_left` is ORC's database's count, never recomputed): `trial.ending` 7 days and 1 day before the last day, `trial.last_day` on it, `trial.over` when `flags.trial_over` is true (the day passed or the budget ran out; ORC then refuses the turns OpsWay's key would pay for), `trial.budget` at 80 % of the cap (`used_usd >= 0.8 * cap_usd`), and `opsway_key.without_trial`. Nothing but `trial.over` once a trial is over. Ids name the fact: a threshold by the trial's last day (`orc:trial:<org>:ends:<ends_on>:in:<n>`), over and budget by the trial's terms (`…:over:<ends_on>:<cap>`, `…:budget:<cap>:80`), so an hourly run that finds nothing new sends ids Mind has seen and Mind ignores them; a changed date or cap is a new event. `opsway_key.without_trial` is a lasting state: one report a day (`…:without-trial:<day in Poland>`), one episode, which Mind habituates to. Each kind is an episode of its own. `source: orc`; the organization as sync/orc's uid `orc:<instance>:org:<uuid>` labelled with its name, and its tenant `orc:<instance>:tenant:<uuid>`; no people. The summary gives the last day, the budget, OpsWay's key's use this week and whose turns keep working (the organization's own key, members' personal keys). **Org tokens** (`kind: org_token`): every org API token in ORC's token-expiry report (`days=7`), as ORC gives it. `org_token.expiring` when `days_left` has reached 7, and again when it has reached 1 (the smallest threshold reached, so a missed run loses nothing), `org_token.expired` when ORC says `expired`; ids `orc:org-token:<token>:expires:<expires_at>:in:7` / `:in:1` / `:expired`, each its own episode, so each token and threshold reaches Mind once. Refs: the organization, its tenant and the environment `orc:<instance>:odoo-env:<uuid>`. A token a newer one on its environment outlives (`newer_token`) is sent with importance 2 (`ORC_SUPERSEDED_TOKENS=low`, the default) or not at all (`drop`). **ORC's expiry register** (`kind: orc_expiry`): every item of ORC's own certificates, domains and keys, with ORC's `status`. `orc_expiry.due` when ORC says `due`, at `warn_days` and again at 7 and 1 days left (the smallest reached), `orc_expiry.expired` when ORC says `expired`, ids `orc:expiry:<item>:expires:<expires_on>:in:<n>` / `:expired`; `orc_expiry.unknown` for an item that expires on a date ORC never recorded, a lasting state reported once a week (`orc:expiry:<item>:unknown:<ISO week>`, one episode). Ref: ORC's platform record `osnova:<OSNOVA_INSTANCE>:platform:<instance>` (readers/orc), so the agent that looks after ORC is woken |
| Support tickets | `/push/jira-support`, from `jira-changed-support` (`support.py`). An issue of project `SUPPORT_PROJECT` (OSNOVA) on `JIRA_SITE` (example) labelled `osnova-<key>`, `<key>` a client in `SUPPORT_INSTANCES`, and its comments and changes (which carry `issue_labels`); `opsway` is never a client (its Mind has them through `/push/jira`), and the service refuses to start with it listed. The event is the Jira one above, same id, uids (`jira:example:issue\|project\|comment\|change:…`), title and text, but with no address Jira gives for a person: its people by name and part only, no uid (every Jira account on these tickets is OpsWay's; support names OpsWay's people by display name, never email). Restricted comments never. Sent to `https://<domain>/mind/v1/observe` of each client it is for, with that client's token (`SUPPORT_MIND_TOKEN_<KEY>`, mounted from its own secret), never following a redirect; every client tried at once, each within `SUPPORT_TIMEOUT` (20 s). A comment's text goes as written, addresses typed in it included. A deleted issue goes nowhere (its labels are gone with it). The client's agent that follows `jira:example:project:OSNOVA` hears it, and reads the whole ticket with support's `read_ticket` |
| Into Mind | One event per push (none for a GitHub push its pull request carries, above); older than `LIVE_HOURS` (24): history, remembered, waking nobody. **No privacy screen**: Mind keeps up to 1,500 characters of every event it is sent (the text, else its summary), readable across the organization; what must stay private is never sent (a thread labelled Private) |
| Answer | 204 done (whatever became of it); 503 Mind didn't take it (Pub/Sub retries, then the dead-letter topic). A support ticket for several clients: 503 if any didn't take it (the others keep one of each id). Logs carry outcomes only, and a client's key, never a token |

## Setting it up

```
./deploy/10_identity.sh       # the runner and the push service accounts (no keys)
./deploy/20_secret.sh         # the secrets (the deployment's, one per support client); then add their values from files (the script says how)
./deploy/40_deploy.sh         # build, deploy (twice on the very first deploy: the audience is its own URL)
./deploy/50_subscriptions.sh  # the push subscriptions and their dead-letter topics, from now
```

### Support clients' tokens

- **Every connector deploy needs every client listed in `SUPPORT_INSTANCES` to have an enabled
  version of its secret.** Cloud Run resolves each mounted secret when it starts an instance: a
  missing version fails the deploy, and a version disabled or destroyed later stops every new
  instance from starting (on the next cold start), taking down every route, OpsWay's own
  included. Remove a client from `SUPPORT_INSTANCES` and redeploy before retiring its secret.
- **A new client**: its entry in `SUPPORT_INSTANCES` (`deploy/env.sh`,
  `<key>:<domain>:<secret>`, the key as support's, `^[a-z0-9-]{2,16}$`), then `20_secret.sh` and
  its token's version from a file, then `40_deploy.sh`. The subscription doesn't change.
- **Rotating a client's token**: add the new value as a new version (`gcloud secrets versions add
  <secret> --project=example-topics --data-file=<file>`), then `40_deploy.sh`, so every instance
  starts with it; only then disable the old version.

### Rollout of support tickets

Not live until these have run, in order:

1. The client's Mind token (issued by its OSNOVA's operator) in its secret:
   `20_secret.sh`, then `gcloud secrets versions add osnova-mind-token-globex
   --project=example-topics --data-file=<file>`.
2. jira-sync deployed with `issue_labels` (`sync/jira/deploy/30_build.sh`, `40_deploy.sh`);
   before it, comments and changes go to no client.
3. `40_deploy.sh`, then `50_subscriptions.sh` (makes `jira-changed-support`, filtered, and its
   dead-letter topic).
4. At the client, its support agent follows `jira:example:project:OSNOVA` (a Charter change
   its holder approves).
5. Read the subscription back from `gcloud`.

