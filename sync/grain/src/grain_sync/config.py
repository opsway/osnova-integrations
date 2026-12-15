"""Environment-driven settings.

Three differences from the other three syncs, all of them consequences of what
Grain is rather than preferences.

**A recording has no version.** Jira hands back `updated`, Odoo `write_date`,
GitHub a ref-head digest. Grain's recording object carries `start_datetime`,
`end_datetime` and `duration_ms` and nothing that says when the record last
changed — while titles get edited, tags get added and participants get resolved
days later. So the version is a digest of exactly the fields this sync stores,
which is the same answer `sync/jira` reached for a project with no timestamp.
See `reconcile.version_of`.

**There is no meeting list, and no project filter either.** Scope is every
recording the workspace token can see, because a meeting's project is not a fact
any source states — Grain has no project field, and the title is prose. That is
also why this sync writes no `Meeting -> Project` edge at all.

**No transcript, no graph.** Since Mycelium's retirement the sync
only runs the `grain-ingested` stream; the transcript, `grain-changed`, the
graph writes, `FULL`, `RESYNC_UIDS` and Fleet's doorbell went with it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Dependency order, as in the other three syncs: an account is written before the
# meeting edges that point at it. `merge_edges` refuses an edge whose endpoints
# are missing and reports the refusal as a count, so reading out of order does
# not corrupt anything — it quietly drops edges, which is worse than an error
# because nothing fails.
READ_ORDER: tuple[str, ...] = ("meeting",)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- instance ---
    # Part of every uid this sync writes (`grain:{workspace}:meeting:{id}`), so
    # it is identity rather than configuration: changing it after an ingest forks
    # every node. A slug rather than Grain's workspace UUID because a uid is read
    # by people, and because the UUID is not more unique than the slug in a graph
    # that will never hold two Grain workspaces. No default: the deploy sets it.
    grain_workspace: str

    # The Jira site slug, used to build the uid of a project a recording's tag
    # names.
    #
    # This is the one place grain-sync reaches into another lane's uid scheme,
    # and it is the same deliberate coupling `sync/github` has for the issue a
    # commit cites: a `Meeting -[:IN_PROJECT]-> Project` edge needs the project's
    # uid, the project belongs to the jira lane, and `jira:{site}:project:{KEY}`
    # is that lane's stated shape.
    #
    # A wrong slug is safe rather than corrupting: `merge_edges` refuses an edge
    # whose endpoint is absent and returns it as skipped, so every tag would be
    # reported unresolved and nothing would be written. Loud, in the one log line
    # that counts them.
    jira_site: str

    # Participant labels that are a room or a shared client machine rather than a person
    # (`ingest.py`), comma-separated, any case. No default: the deploy sets it from its settings.
    not_people: str

    # --- credentials ---
    grain_token: str = ""
    grain_base_url: str = "https://api.grain.com"
    # Pinned deliberately. Grain versions its public API by date and serves the
    # version the caller names; an unpinned client changes behaviour when Grain
    # ships rather than when we deploy. A bump is a decision, made after reading
    # what changed.
    # 2026-10-01 since 2026-10-30 (2025-10-31 deprecated): additive for every
    # endpoint and field this sync reads — `sensitivity`, `sensitivity_source` and
    # the `sensitivity_matches` include are new, nothing used was removed.
    grain_api_version: str = "2026-10-01"

    # --- destination ---
    # The project holding the topic (example-topics, a GCP project id kept after
    # Mycelium itself was retired).
    topic_project_id: str = ""
    dry_run: bool = True

    # The `grain-ingested` stream (stream.py): one record per fact change about a
    # recording, for osnova-connector → OSNOVA's Mind. Required to publish: it is the only
    # thing this sync does.
    ingested_topic: str = "grain-ingested"
    # What the stream has published, per recording (digests only): a Firestore database of its
    # own in this job's project. Empty project means the job's own.
    stream_project_id: str = ""
    stream_database: str = "grain-ingest"

    # --- scope ---
    entities: str = ""

    # Recording ids to inspect instead of syncing: print every participant row
    # Grain returns and exit. Writes nothing, publishes nothing, and refuses an
    # empty list, so it cannot become a sweep by accident.
    #
    # It exists because the question "is a participant id the same person across
    # two recordings" is unanswerable from the mirror — an addressed account is
    # keyed on its address and the id is discarded — and unanswerable from
    # Grain's MCP, which returns no participant ids at all. Only the public API's
    # raw response holds it, and guessing at it instead of reading it was a
    # mistake worth building an instrument to avoid repeating.
    diagnose_recordings: str = ""

    # Interrogate the API's own capabilities and print what it says: which
    # collections exist, which `include` keys the closed request schema accepts,
    # and whether anything exposes the person id the MCP has. Reads only; the
    # optional value is a recording id to use as the sample.
    probe: str = ""

    # How far back an ordinary run lists, in days. `0` means the whole history.
    #
    # This exists because the corpus is not the size this component was designed
    # against. The first live run found thousands of recordings, and Grain pages
    # them about eighteen at a time: a full listing is hundreds of requests, more
    # than the 300-per-minute budget for the whole workspace, and it duly earned
    # 429s. Hourly, that is thousands of requests a day to notice a handful of
    # new meetings.
    #
    # So the cadence is split, as recommended anyway —
    # it lists Grain recordings as a *monthly* "batch existence check", not a
    # per-run one:
    #
    #   * ordinary runs are windowed and cheap (a week is ~3 requests), and they
    #     tombstone nothing, because absence outside a window means nothing;
    #   * the sweep runs with `LOOKBACK_DAYS=0`, lists everything, and is the only
    #     run that can decide a recording is gone.
    #
    # Seven days rather than one: a recording can be re-titled, re-tagged or have
    # a participant resolved days after the call, and those changes carry no
    # timestamp for a narrower window to catch.
    lookback_days: int = 7

    # An explicit ISO-8601 lower bound, which overrides `lookback_days`. For
    # bounding a deliberate one-off run. Like any windowed run, it tombstones
    # nothing.
    since: str = ""

    # An ISO-8601 date (or datetime; a bare date is midnight UTC). When set, a recording the
    # stream has never seen whose start is before it is remembered with its current digests
    # and **not published** — the same silent baseline as go-live (stream.py, "No flood at
    # go-live") — so it never arrives as `recorded`, while a later change to it publishes
    # `updated` or `notes` as usual. An unseen recording on or after it, or with no start, is
    # `recorded` as today.
    #
    # It exists for a stream that suddenly sees more of a seeded workspace, which would
    # otherwise announce all of it as news: a credential with a wider reach (the Workspace
    # Access Token listed older recordings the personal token never could), or a scope that
    # widens (`SKIP_RESTRICTED` turned off). Passed for one execution, or set on the job from
    # the settings with the date the scope widened, so the hourly runs and the nightly sweep
    # all hold the history back. Empty (the default) changes nothing.
    baseline_before: str = ""

    # Recordings whose `share_state` is `restricted` — shared in Grain with named people,
    # not with the workspace. Mind's audience is the whole organisation, so sending one
    # widens an audience the source narrowed: its title, participants, summary and action
    # items become readable by everyone (never its transcript, which nothing here fetches).
    # Whether to do that is each deployment's decision, stated in its settings
    # (deploy/env.sh requires it); skipped by default, so a run with no settings never
    # widens anything. Skipped, a recording that becomes restricted leaves the listing and
    # the sweep announces it `deleted`; kept, it stays, and the change is `updated`.
    skip_restricted: bool = True

    # The share of the expected set that may vanish in one run before it refuses
    # to continue: *"If more than a threshold
    # share of one source's records appear missing in a single sweep, that is an
    # authentication or API problem, not deletions. Halt the sweep, mark nothing,
    # alert."*
    #
    # It bites differently here than in the other syncs. There is no per-record
    # failure to count: a Grain listing either returns a page or raises, so a
    # token that lost workspace scope does not fail 400 times — it succeeds once,
    # thinly, and every recording it can no longer see reads as deleted. A
    # workspace token downgraded to personal scope is exactly that shape, and it
    # is not hypothetical: the personal listing is the same endpoint.
    #
    # 0.25 rather than github's 0.5: a run should never legitimately lose a
    # quarter of the corpus, because Grain deletion is a per-recording act
    # somebody performs by hand.
    max_gone_share: float = 0.25

    log_level: str = "INFO"

    @field_validator("grain_workspace")
    @classmethod
    def _workspace_is_a_slug(cls, v: str) -> str:
        if v and not re.fullmatch(r"[A-Za-z0-9._-]+", v):
            raise ValueError(
                f"grain_workspace must be a plain slug (got {v!r}) — it is part of every uid"
            )
        return v.strip().lower()

    @field_validator("baseline_before")
    @classmethod
    def _baseline_before_is_a_date(cls, v: str) -> str:
        # Refused at start-up: a typo must not quietly mean "baseline nothing" (and publish
        # every unseen recording) or be read as some other date.
        v = v.strip()
        if v:
            try:
                datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError as e:
                raise ValueError(
                    f"BASELINE_BEFORE must be an ISO-8601 date such as 2026-11-01 (got {v!r})"
                ) from e
        return v

    @property
    def baseline_cutoff(self) -> datetime | None:
        """`BASELINE_BEFORE` as an aware datetime (a bare date is midnight UTC), or None."""
        if not self.baseline_before:
            return None
        at = datetime.fromisoformat(self.baseline_before.replace("Z", "+00:00"))
        return at if at.tzinfo else at.replace(tzinfo=UTC)

    @property
    def rooms(self) -> frozenset[str]:
        """`NOT_PEOPLE` as the lower-case labels `ingest.is_bot` compares against."""
        return frozenset(x.strip().lower() for x in self.not_people.split(",") if x.strip())

    def require_credentials(self) -> None:
        """Fail before the first request, naming what is missing.

        A 401 from Grain and an unset variable are the same symptom and very
        different fixes, and the token is the one value that must never appear in
        the message that explains it.
        """
        if not self.grain_token:
            raise ValueError(
                "missing GRAIN_TOKEN — set it in sync/grain/.env or the deployed "
                "secret. A Workspace Access Token (what is deployed): a personal "
                "token lists only what its owner can see, and every other recording "
                "would read as deleted."
            )
        if not self.grain_workspace:
            raise ValueError(
                "GRAIN_WORKSPACE is empty — it is part of every uid this sync writes"
            )

    @property
    def diagnose_ids(self) -> list[str]:
        return [x.strip() for x in self.diagnose_recordings.split(",") if x.strip()]

    @property
    def read_order(self) -> tuple[str, ...]:
        wanted = {e.strip() for e in self.entities.split(",") if e.strip()}
        if not wanted:
            return READ_ORDER
        return tuple(e for e in READ_ORDER if e in wanted)

    def window_start(self, now: datetime | None = None) -> str:
        """The `after_datetime` this run should ask for, or `""` for everything.

        An explicit `SINCE` wins, then `LOOKBACK_DAYS`, then nothing. Computed
        here rather than in the client so that one place decides, and so the
        answer is testable without a clock.
        """
        if self.since:
            return self.since
        if self.lookback_days <= 0:
            return ""
        start = (now or datetime.now(UTC)) - timedelta(days=self.lookback_days)
        # Whole seconds and an explicit `Z`. Grain accepts ISO-8601; microseconds
        # buy nothing and make two runs an hour apart look like different
        # questions.
        return start.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def meeting_uid(self, recording_id: str) -> str:
        """`grain:{workspace}:meeting:{recording_id}`.

        Grain's recording id is a UUID it mints and never reuses: it survives a
        title edit, a re-transcription, a tag, and being moved between teams —
        as an immutable key must be. The share URL
        is *not* it: the URL carries a per-share token that changes when a
        recording is re-shared, which is the `recording_url` incident the README
        records, and it is stored as a property rather than as identity.
        """
        return f"grain:{self.grain_workspace}:meeting:{recording_id}"

    def project_uid(self, key: str) -> str:
        """`jira:{site}:project:{KEY}` — the jira lane's shape, built here.

        See `jira_site` for why this coupling exists and why getting it wrong
        fails visibly instead of quietly.
        """
        return f"jira:{self.jira_site}:project:{key.upper()}"

    def account_uid(self, email: str) -> str:
        """A participant Grain gave an address for.

        Keyed on the email because it is the only identifier the REST API offers
        that survives across recordings. Measured, and each measurement cost a
        wrong assumption first:

        * `participants[].id` is a **row** id, not a person — 15 distinct ids
          across 3 recordings for the same six people, and the same colleague
          carries a different one in every meeting;
        * the REST API has no person layer at all — `/persons` and `/companies`
          are 404, and `include.persons`, `include.person_id` and
          `filter.persons` are refused by the closed request schema.

        So the email is what there is. Imperfect and known to be: one human holds
        several addresses (one colleague has two work addresses and a gmail),
        which is a `SAME_AS` per extra address rather than a merge. The addresses
        that do arrive are exact and stable, which is the property a key needs.

        There is no `person_uid` beside this one. The person layer is real and
        this job cannot reach it, and the phase that was going to mint
        person-keyed nodes resolved labels by judgement instead, stamping the
        answer on the attendance edge. A uid scheme nothing mints is a
        promise rather than a key, so it is not kept here.
        """
        return f"grain:{self.grain_workspace}:account:{email.strip().lower()}"

@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
