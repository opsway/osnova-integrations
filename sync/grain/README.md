# grain-sync

Lists the recordings the Grain workspace holds and publishes what changed about
each one to `grain-ingested`, which osnova-connector pushes into OSNOVA's Mind.
It is the only component that reads Grain.

    python -m grain_sync

`DRY_RUN=true` (the default) lists and plans against the stream's state, then
reports what it would publish and touches neither the topic nor the state.

## The `grain-ingested` stream

The run publishes one record per fact change about a recording to
`grain-ingested` (`example-topics`, a GCP project id that outlived Mycelium), the way
`readers/google` publishes `calendar-ingested`: the reader publishes every fact
change and each consumer filters. Its consumer today is
`connectors/osnova`, which maps `recorded` and `notes` to Mind events.

| kind | when |
|---|---|
| `recorded` | the first time the stream sees a recording; Grain's notes ride along when it has written them |
| `notes` | Grain's summary or action items appeared, or changed, after that (`notes_first` says which) |
| `updated` | a stored field moved — title, time, participants, share state (a digest, `version`) |
| `deleted` | gone from a full listing: deleted in Grain, or newly restricted where `SKIP_RESTRICTED=true` |

**The record** (`stream.build_record`): recording id and uid (`grain:<ws>:meeting:<id>`), title,
start/end, duration, the Grain link, the owner (first recorder) and recorders,
participants with an address (name, email, attended or only invited) and the
labels without one, scope, capture source, share state, Grain's `sensitivity`
and the names of the rules that set it (`sensitivity_rules`; the matched snippet
and label are cut in the Grain client and never leave it),
tags, the calendar invitation's `ical_uid` and scheduled window, Grain's AI
summary and action items, and `notes_version` (a digest of the summary and each
item's text and assignee — ticking an item off is not new notes). **Never the
transcript, highlights or the recording verbatim**; `tests/test_stream.py`
fails if any reaches it. Restricted recordings reach it only with
`SKIP_RESTRICTED=false` (Configuration).

**No flood at go-live.** The stream remembers, per recording, the digests it
last published, in a Firestore database of its own (`grain-ingest` in
`example-sync`; digests only — no title, no summary, no address). Until the first
full listing (the nightly sweep) has been remembered, every recording a run
lists is a silent baseline. After that sweep the stream is *seeded*, and a
recording it has never seen is `recorded`. State is written only after every
publish is confirmed; a retry republishes the same event ids and Mind keeps one.

**Deletions come from the state.** On the sweep, a remembered recording the
listing no longer holds is `deleted`: deleted in Grain, or newly restricted where
`SKIP_RESTRICTED=true` drops restricted recordings from the listing. With
`SKIP_RESTRICTED=false` a recording that becomes restricted is still listed, and
its new share state is `updated`, not a deletion. If more than
`MAX_GONE_SHARE` (25%) vanished at once the run halts and publishes nothing — the
shape of a workspace token downgraded to personal scope.

**Calendar.** Where Grain matched the calendar invitation it reports the
iCalUID, and the connector refs the calendar meeting
(`gcal:<instance>:event:<sha256(iCalUID)[:24]>`, the calendar mapping's uid), so
Mind joins the recording to the meeting.

**DPIA note.** With this stream, meeting content reaches OSNOVA's Mind: titles,
times, participants' names and addresses (internal and external — clients,
candidates, vendors), the recording link, and Grain's AI summary and action
items, which paraphrase what was said. Not the transcript. Restricted recordings
(shared in Grain with named people only) are sent too with `SKIP_RESTRICTED=false`,
as OpsWay's deployment has it since 2026-12-15: the people a recording was shared
with are then no longer the limit, and everyone in the organization's OSNOVA can
read its title, participants, summary and action items in Mind, though not the
transcript. Recordings Grain classifies `sensitive` are sent, flagged
with the names of the rules that matched; Mind has no privacy screen: it keeps up
to 1,500 characters of every event it is sent (the text, else its summary),
readable across the organization. The DPIA, the staff notice and the third-party
notice must say so.

## Configuration

See [.env.example](.env.example). `GRAIN_TOKEN` is a **Workspace Access Token**
(since 2026-11-17, Grain Business; secret `grain-token`, read as `latest`): its
scope is the token's, not one person's role. This sync never writes to
Grain — three endpoints, all reads. Grain issues no read-only token, so the
credential is wider than the code, which is why it is bound to one secret and one
job.

`DIAGNOSE_RECORDINGS` prints every participant row Grain returns for the named
recordings and writes nothing; `PROBE=true` asks the API which collections and
`include` keys it actually supports. Both exist because identity questions here
kept being answered by inference when the raw response was one call away.

`LOOKBACK_DAYS=0` makes any run a full sweep. `SINCE` pins an explicit lower bound
for a deliberate one-off. Neither a windowed run nor a `SINCE` run announces a
deletion.

`SKIP_RESTRICTED` (settings, required: `true` or `false`) decides whether
recordings Grain shares with named people only (`share_state: restricted`) reach
Mind. `true` skips them (the run counts them as `restricted skipped`), and one
that becomes restricted leaves the listing, so the sweep announces it `deleted`.
`false` sends them like any other, and one that becomes restricted stays listed
and is `updated`. Turning it off on a seeded stream needs `BASELINE_BEFORE` set
to that day, or the next sweep announces every older restricted recording as
`recorded`.

### A baseline date: `BASELINE_BEFORE`

When a seeded stream suddenly sees more — the Workspace Access Token listed older
recordings the personal token never could; `SKIP_RESTRICTED=false` lets restricted
recordings in — it would announce every one of them as `recorded`.
`BASELINE_BEFORE=<ISO date>` (a bare date is midnight
UTC) makes a recording the stream has **never seen** and that **started before**
that date a silent baseline, exactly like go-live: its current digests are
remembered and nothing is published, so it never arrives as `recorded`, while a
later change to it publishes `updated` or `notes` as usual. A recording on or after
the date, one with no start, and anything already remembered behave as without it.
It works on any run, windowed or sweep; a dry run reports `would_baseline` and
`would_publish` (and the run's `stream baseline` / `stream recorded` counts), and a
real run writes the baselines with the rest of the state, after every publish is
confirmed.

It comes from the settings (`grain-sync.env`; empty is allowed) and `40_deploy.sh`
sets it on the job, so every scheduled run, the hourly ones and the sweep, holds
that history back; `99_verify.sh` fails when the job's value is not the settings'.
While it is set, a recording that first appears later with an older start is
history too. For a single execution instead:

    gcloud run jobs execute grain-sync --region=europe-west1 --project=example-sync \
      --update-env-vars=BASELINE_BEFORE=2026-11-01,LOOKBACK_DAYS=0,DRY_RUN=true --wait

then the same with `DRY_RUN=false` once the dry run's counts read right.

## Deploy

    ./deploy/00_project.sh     # asserts example-sync (shared)
    ./deploy/10_identity.sh    # grain-sync SA, scheduler SA, grain-token secret
    ./deploy/20_topic.sh       # grain-ingested, publish-only
    ./deploy/25_state.sh       # the stream's Firestore database, grain-sync's grant on it alone
    ./deploy/30_build.sh       # tests, then the image
    ./deploy/40_deploy.sh      # the job, hourly, and the nightly sweep
    ./deploy/99_verify.sh      # fail-closed checks

`40_deploy.sh` deploys `DRY_RUN` as given in the environment. Not given, it keeps
the deployed job's value, and only a first deploy (no job yet) takes `true`; it
prints which value and why. A redeploy to ship code leaves publishing as it was,
and a flip is explicit: `DRY_RUN=false ./deploy/40_deploy.sh`. A job it cannot
read refuses the deploy until `DRY_RUN` is given.

The order crosses components: `20_topic.sh` and `25_state.sh` here, then
`connectors/osnova` (`40_deploy.sh` for `/push/grain`, `50_subscriptions.sh` for
`grain-ingested-osnova`), then `30_build.sh` and `40_deploy.sh` here, which
refuses to deploy until all three exist.
