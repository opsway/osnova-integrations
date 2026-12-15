"""Read Grain and tell OSNOVA's Mind what changed about each recording.

Until 2026-10-30 this sync also diffed every recording against Mycelium, wrote
meetings and attendees into the graph, published the transcript-bearing
`grain-changed` stream for the graph's agents and rang Fleet's doorbell. With
Mycelium retired it does one thing: list the workspace and run the
`grain-ingested` stream (`stream.py`), which remembers what it
published in its own Firestore database and needs nothing else.

**One listing decides everything.** Grain returns the complete record — title,
times, participants, tags, its own summary and action items — in the listing
itself, for one `include` flag. No transcript is requested: it only ever served
the graph's lane.

**The version is computed, not read.** A recording states no `updated_at`, so
the stream's `updated` kind runs on a digest of the normalised fields. See
`reconcile.version_of`.

**Identity: write less.** A participant with an address is a person with that
address; one without is a name in a list on the record — no guess.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import structlog

from . import reconcile
from .config import Settings
from .grain import GrainClient
from .models import Account, Meeting, Participant

log = structlog.get_logger("grain_sync.ingest")


class SourceCollapsed(RuntimeError):
    """Too much of the corpus vanished in one run to trust the diff.

    Raised rather than logged, and it is the difference between a run that is
    wrong and a run that fails. Every other outcome here is recoverable by the
    next run; this one means the next run would be wrong in the same way, and it
    would have announced the corpus deleted by then.
    """


def _dt(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _duration_ms(node: dict[str, Any]) -> int | None:
    """Milliseconds, from `duration_ms` or from `HH:MM:SS`.

    The documented v2 field is `duration_ms`; the deployed API answered
    `"00:11:16"`. Reading only the first is how a field is lost silently, which
    this repository has already paid for once.
    """
    ms = node.get("duration_ms")
    if isinstance(ms, (int, float)):
        return int(ms)
    clock = _text(node.get("duration"))
    if not clock:
        return None
    parts = clock.split(":")
    if not all(p.isdigit() for p in parts) or not 2 <= len(parts) <= 3:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds * 1000


def _text(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


# Software in the participant list. Grain records its own recorder as a
# participant, and every rival notetaker somebody invites shows up the same way:
# `Grain Recorder`, `Spinach AI`, `Meeting Notetaker`, `Fireflies.ai Notetaker
# Max`, `Raj's Fathom Notetaker`, `meeting2@bot.spinach.ai`.
#
# Measured before this existed: `Spinach AI` and `Meeting Notetaker` were among the
# most common labels in the whole corpus, so the identity queue's top five was
# mostly software. `sync/github` has held an
# `accountType: bot` for the same reason since it was written — an automation
# comments more than a person does, and looking for the human behind one is a
# judgement nobody should be asked for.
#
# Skipped at the source rather than marked, because the mirror has no use for
# them: a bot did not attend the meeting, it recorded it. What is kept is the
# *count*, so nothing is silently dropped and the participant arithmetic still
# reconciles.
BOT_DOMAINS = ("bot.", "@bot.")
BOT_WORDS = (
    "grain recorder", "meeting recorder", "notetaker", "note taker", "spinach",
    "fireflies", "fathom", "otter.ai", "read.ai", "avoma", "circleback",
    "sembly", "tl;dv", "tldv", "recorder bot",
)

# Rooms, shared devices and company accounts. Not software and not a person
# either: a client's shared machine dialling into a call shows up under the
# organisation's name (`ACME HOUSE`), so the label names an organisation rather
# than an attendee.
#
# Listed literally rather than pattern-matched, because the only reliable signal
# is that somebody recognised them — an all-caps name is not a rule (a surname in
# caps is still a person). Adding one is a person's judgement, recorded in the
# deployment's settings (`NOT_PEOPLE`, `Settings.rooms`) so it applies to every
# future recording rather than being re-decided each time. Every function below
# that tells people from the rest takes that list as `rooms`.
NO_ROOMS: frozenset[str] = frozenset()


# A participant who dialled in by phone. Grain reports them as a masked number —
# `+1 555-***-**01`, `+1 555-***-**02` — which is stable enough to key and useless
# as an identity, because the digits that would identify the human are the ones
# Grain masks. The first was among the most common labels in the corpus.
#
# Skipped rather than kept as a label: a label exists so somebody can resolve it,
# and nobody can resolve this one. What is kept is the count, so a meeting still
# says that a person was in the room unaccounted for.
def is_dial_in(name: str) -> bool:
    """Whether a participant label is a phone number rather than a name.

    No letters at all, and enough digits or mask characters to be a number. A
    person's display name has letters in it; that is the whole of the test, and
    it is deliberately not a regular expression over phone formats — Grain masks
    them differently by country and a format list would rot.
    """
    label = (name or "").strip()
    if not label or any(ch.isalpha() for ch in label):
        return False
    return sum(1 for ch in label if ch.isdigit() or ch == "*") >= 5


def is_bot(name: str, email: str | None, rooms: frozenset[str] = NO_ROOMS) -> bool:
    """Whether a participant row is something other than a person.

    Software, or a room. Both are rows the mirror has no use for: a bot recorded
    the meeting rather than attending it, and a shared client machine names an
    organisation rather than an attendee.

    Deliberately a name-and-domain rule and nothing cleverer. It is the one place
    in this sync where a *string* decides something, and it is safe in a way the
    identity matching was not: being wrong drops one row from one meeting, where
    being wrong about an identity attributes somebody's work to a stranger.

    Kept narrow for the same reason. `ai` alone would match `Mark`, and
    `bot` alone would match `Ben` — so the words are product names and the
    domain test is a `bot.` subdomain, both of which a human's row does not carry.
    """
    haystack = f"{(name or '').lower()} {(email or '').lower()}"
    if any(d in (email or "").lower() for d in BOT_DOMAINS):
        return True
    if (name or "").strip().lower() in rooms:
        return True
    return any(w in haystack for w in BOT_WORDS)


def unmapped_rows(node: dict[str, Any]) -> int:
    """Participant rows carrying neither a name nor an address.

    Nothing can be said about them — not even a label — so they are dropped, and
    counted here because a dropped row that nothing counts is indistinguishable
    from a bug. This is the third reason a row does not become a person, after
    software and duplication.
    """
    return sum(1 for p in (node.get("participants") or [])
               if isinstance(p, dict)
               and not (_text(p.get("name")) or _text(p.get("display_name")))
               and not _text(p.get("email")))


def participants_of(node: dict[str, Any], rooms: frozenset[str] = NO_ROOMS) -> list[Participant]:
    """The attendee list, normalised, whatever Grain called the fields.

    Kept tolerant on purpose. This is the field that changed shape between the
    version of the API the first prototype used and the one documented today, and
    it is also the field whose loss would be silent: a mapper that quietly finds
    no participants produces meetings with no attendance and a perfectly clean
    diff. The README records exactly that failure once already, on
    `recording_url`.
    """
    out: list[Participant] = []
    for p in node.get("participants") or []:
        if not isinstance(p, dict):
            continue
        name = _text(p.get("name")) or _text(p.get("display_name")) or ""
        email = _text(p.get("email"))
        if not name and not email:
            continue
        if is_bot(name, email, rooms) or is_dial_in(name):
            # Software, a room, or a phone number. Counted by the caller, never
            # mirrored: none of them is a person anybody can resolve.
            continue
        out.append(Participant(
            participant_id=_text(p.get("id")) or _text(p.get("participant_id")),
            name=name or email or "",
            email=email.lower() if email else None,
            scope=_text(p.get("scope")) or "unknown",
            # Absent means present: Grain sets this false to say it did *not*
            # observe them. Defaulting the other way would report every attendee
            # of every meeting as a no-show on an API version that omits it.
            confirmed_attendee=bool(p.get("confirmed_attendee", True)),
        ))
    return out


# A Grain tag that names a Jira project: `LMN2`, `ACMECD`, `AC`. Upper-case
# because a project key is, and bounded at 15 characters because the longest one
# in the graph is 9 (`ACMEB2B`) and a longer match is a word, not a key.
#
# Deliberately strict, and the check that follows it is stricter still: a tag
# only becomes an edge if the graph holds a project with that key, which
# `merge_edges` decides by refusing an edge with a missing endpoint. That is what
# makes this a fact rather than a guess — the pattern proposes, the graph
# disposes, and a tag like `backorders` or `urgent` simply never resolves.
PROJECT_TAG = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,14}$")


def projects_from_tags(s: Settings, tags: list[str]) -> tuple[list[str], list[str]]:
    """Split a recording's tags into the projects they name and the rest.

    A tag is somebody's judgement, but it is a judgement *stated in the source* —
    the same kind of thing as an issue key typed into a commit message, and the
    same reason `sync/github` writes `IMPLEMENTS` for a cited key and nothing for
    an uncited one. This sync never infers a project from a title, a participant
    or a domain:

    Unresolved tags come back rather than being dropped, because the difference
    between the two lists is the only visible measure of whether tagging is a
    habit anybody has.
    """
    projects: list[str] = []
    loose: list[str] = []
    for tag in tags:
        if PROJECT_TAG.match(tag):
            projects.append(s.project_uid(tag))
        else:
            loose.append(tag)
    return sorted(set(projects)), loose


def recorders_of(node: dict[str, Any], rooms: frozenset[str] = NO_ROOMS) -> list[Participant]:
    """Whoever captured the recording, as Grain's `recorders` list.

    Always workspace users, so always with an address — which is why this list
    matters most in the case where the participant list is useless: an audio file
    uploaded after the fact, where every speaker is `Speaker 1` and the uploader
    is the only identified human in the record.

    They are **not** folded into attendance. Somebody can upload a recording of a
    meeting they were not in, and an attendance edge asserting otherwise is the
    kind of quietly-wrong claim this lane is built to avoid. `AUTHORED_BY` says
    exactly what the source says — who made this thing — and it is the relation
    the ontology already uses for "who wrote this". A recorder who was also in
    the room appears in `participants` too, and gets both edges honestly.
    """
    out: list[Participant] = []
    for r in node.get("recorders") or []:
        if not isinstance(r, dict):
            continue
        email = _text(r.get("email"))
        name = _text(r.get("name")) or ""
        if is_bot(name, email, rooms) or is_dial_in(name):
            # Grain's own recorder shows up here as well as in the participant
            # list, and it is software in both places.
            continue
        if not email:
            # A recorder with no address is not keyable and not scoped to the
            # recording in any useful way — unlike a speaker, they are not
            # claimed to have been present, so there is nothing to write.
            continue
        out.append(Participant(participant_id=_text(r.get("id")),
                               name=_text(r.get("name")) or email,
                               email=email.lower(), scope="internal"))
    return out


def bots_in(node: dict[str, Any], rooms: frozenset[str] = NO_ROOMS) -> int:
    """How many participant rows were software or a room. Kept so nothing is lost."""
    return sum(1 for p in (node.get("participants") or [])
               if isinstance(p, dict) and is_bot(str(p.get("name") or ""),
                                                 p.get("email"), rooms))


def dial_ins_in(node: dict[str, Any], rooms: frozenset[str] = NO_ROOMS) -> int:
    """How many participant rows were a phone number rather than a name."""
    return sum(1 for p in (node.get("participants") or [])
               if isinstance(p, dict)
               and not is_bot(str(p.get("name") or ""), p.get("email"), rooms)
               and is_dial_in(str(p.get("name") or "")))


def to_meeting(s: Settings, node: dict[str, Any],
               participants: list[Participant]) -> tuple[Meeting, dict[str, Account]]:
    """One recording, and the accounts its participants imply.

    Returned together because the split between them *is* the identity decision,
    and it is made here and nowhere else: an address makes an account that is the
    same node in every recording, and its absence makes a label on the meeting
    and nothing more. Neither is a person.
    """
    accounts: dict[str, Account] = {}
    attendees: list[str] = []
    invited: list[str] = []
    recorders: list[str] = []
    unresolved: list[str] = []
    merged = 0
    recording_id = str(node.get("id") or "")

    for r in recorders_of(node, s.rooms):
        uid = s.account_uid(r.email or "")
        accounts.setdefault(uid, Account(
            uid=uid, workspace=s.grain_workspace, key=(r.email or "").lower(),
            name=r.name, email=(r.email or "").lower(), scope=r.scope,
            account_type="grain",
        ))
        recorders.append(uid)

    # Grain's participant list is a **join of two sources it does not reconcile**:
    # the calendar invitation, which carries names and addresses, and the in-call
    # roster, which carries display labels and no addresses. Its own UI shows both
    # — six people with addresses, then "Unknown · 3 Participants" repeating two
    # of them plus the recorder bot.
    #
    # So a row with no address whose name matches an addressed row *in the same
    # recording* is not a second person; it is the same person seen by the other
    # source. Merged here, where the claim is checkable: one recording, one exact
    # name, and a person cannot attend as two participants. Nothing is matched
    # across recordings — that inference is what produced hundreds of nodes for one
    # colleague.
    #
    # Measured: about a third of the addressless rows are exactly this.
    addressed_by_name = {p.name.strip().lower(): p for p in participants
                         if p.email and p.name}

    for p in participants:
        if not p.email:
            twin = addressed_by_name.get(p.name.strip().lower())
            if twin is not None:
                merged += 1
                # The observation half of the pair. The facts are unioned rather
                # than one replacing the other: in most of these pairs the
                # addressed row says `confirmed: false` (invited) and this one
                # says `true` (observed), so keeping only the addressed row would
                # record thousands of attendances as invited-but-absent.
                if p.confirmed_attendee:
                    twin.confirmed_attendee = True
                continue
            # Genuinely unplaceable. Nothing the REST API offers identifies this
            # participant: the row id changes every recording (15 ids across 3
            # recordings of the same six people) and the person layer that would
            # identify them answers a service credential with 403. Recording the
            # label is what the mirror can honestly assert; a person turns it
            # into an account.
            unresolved.append(p.name)
            continue

    # Second pass, because the merge above may have flipped `confirmed_attendee`
    # on an addressed row and the edge it produces depends on it.
    for p in participants:
        if not p.email:
            continue
        uid = s.account_uid(p.email)
        accounts[uid] = Account(
            uid=uid, workspace=s.grain_workspace, key=p.email.lower(),
            # The display name from this recording. Grain reports the same human
            # differently across meetings — an address-book entry here, a Zoom
            # label there — and the account keeps whichever was seen last. The
            # address is what makes it one node either way.
            name=p.name or p.email, email=p.email.lower(), scope=p.scope,
            account_type="grain",
        )
        (attendees if p.confirmed_attendee else invited).append(uid)

    # Grain's own definition — "only-internal participants, or some participants
    # external to the workspace's email domain" — computed here because the public
    # API does not return it. It exists as a *filter* on the listing and as a field
    # on Grain's MCP shape, and the first full sweep proved its absence the
    # expensive way: `participantScope` was null on every meeting, so the
    # cheapest signal of "was a client in the room" was a property nothing filled.
    #
    # Derived, not inferred: every participant carries the scope Grain assigned it
    # from the address, and this is the same fold Grain applies. `unknown` never
    # decides — an addressless participant says nothing about whether anybody was
    # external — so a meeting is external when somebody is, and internal only when
    # somebody is internal and nobody is external.
    scopes = {p.scope for p in participants}
    if node.get("participant_scope"):
        scope = _text(node.get("participant_scope"))
    elif "external" in scopes:
        scope = "external"
    elif "internal" in scopes:
        scope = "internal"
    else:
        scope = None

    # Everything that did not become a person, counted by cause. Derived here
    # rather than at the call sites so one place owns the arithmetic.
    rows = len(node.get("participants") or [])
    bot_rows = bots_in(node, s.rooms)
    dial_ins = dial_ins_in(node, s.rooms)
    unmapped = unmapped_rows(node)
    people = len(set(attendees) | set(invited)) + len(set(unresolved))

    tags = sorted({str(t).strip() for t in (node.get("tags") or []) if str(t).strip()})
    projects, loose = projects_from_tags(s, tags)

    calendar = node.get("calendar_event") or {}
    teams = [_text(t.get("name")) for t in (node.get("teams") or [])
             if isinstance(t, dict)]
    meeting_type = node.get("meeting_type") or {}
    recording_id = str(node.get("id") or "")

    meeting = Meeting(
        uid=s.meeting_uid(recording_id),
        recording_id=recording_id,
        workspace=s.grain_workspace,
        name=_text(node.get("title")) or recording_id,
        started_at=_dt(node.get("start_datetime")),
        ended_at=_dt(node.get("end_datetime")),
        duration_ms=_duration_ms(node),
        capture_source=_text(node.get("source")),
        media_type=_text(node.get("media_type")),
        share_state=_text(node.get("share_state")),
        # `url` in the documented shape, `recording_url` in the shape the
        # deployed API answered with. Both accepted rather than lose the link a
        # person follows to watch the meeting — which is the field this
        # repository already lost once.
        url=_text(node.get("url")) or _text(node.get("recording_url")),
        participant_scope=scope,
        ical_uid=_text(calendar.get("ical_uid")),
        tags=tags,
        project_uids=projects,
        unresolved_tags=loose,
        team_names=sorted({t for t in teams if t}),
        meeting_type=_text(meeting_type.get("name")) if isinstance(meeting_type, dict) else None,
        attendee_uids=sorted(set(attendees)),
        invited_uids=sorted(set(invited) - set(attendees)),
        recorder_uids=sorted(set(recorders)),
        # Sorted and de-duplicated: Grain lists the same label twice in a few
        # recordings (somebody rejoining), and two identical names are one label
        # as far as anything downstream is concerned.
        unresolved_participants=sorted(set(unresolved)),
        unresolved_participant_count=len(set(unresolved)),
        # Distinct people, after every collapse — so that
        # `attended + invited + unresolved == participantCount` holds and a
        # reader can tell a complete attendance list from a partial one.
        participant_count=people,
        bot_participant_count=bot_rows,
        dial_in_participant_count=dial_ins,
        # Every row that did not become a person, by reason. The first version of
        # this counted only the invitation/observation merge and hundreds of meetings
        # failed to reconcile, because rows also collapse when Grain lists one
        # address twice or one label twice. A count that is nearly right is worse
        # than no count: it reads as authoritative.
        #
        #     sourceRowCount == bot + duplicate + unmapped + participantCount
        #
        # holds for every meeting, and `test_the_counts_reconcile` asserts it.
        duplicate_row_count=(rows - bot_rows - dial_ins - unmapped - people),
        unmapped_row_count=unmapped,
        source_row_count=rows,
    )
    meeting.version = reconcile.version_of(_material(meeting))
    return meeting, accounts


def _material(m: Meeting) -> dict[str, Any]:
    """Exactly the fields whose change should make this meeting stale.

    Everything the graph is told, and nothing else. `thumbnail_url` is the reason
    this is a list rather than the whole response: it carries an expiring
    signature, so hashing the response would mark every recording changed on
    every run — a full sync wearing an incremental costume, visible only as cost.
    """
    return {
        "name": m.name,
        "started_at": m.started_at.isoformat() if m.started_at else None,
        "ended_at": m.ended_at.isoformat() if m.ended_at else None,
        "duration_ms": m.duration_ms,
        "capture_source": m.capture_source,
        "media_type": m.media_type,
        "share_state": m.share_state,
        "url": m.url,
        "participant_scope": m.participant_scope,
        "ical_uid": m.ical_uid,
        "tags": m.tags,
        "team_names": m.team_names,
        "meeting_type": m.meeting_type,
        "attendee_uids": m.attendee_uids,
        "invited_uids": m.invited_uids,
        "recorder_uids": m.recorder_uids,
        "unresolved_participants": m.unresolved_participants,
        "unresolved_participant_count": m.unresolved_participant_count,
        "participant_count": m.participant_count,
        # The row accounting is in the digest deliberately. These change when the
        # *mapping rule* changes rather than when Grain changes — a new bot name,
        # a new duplicate case — and including them is what makes a rule fix
        # propagate on the next ordinary run instead of waiting for somebody to
        # remember `FULL=true`. Learned the hard way: a mapping change that left
        # the digest untouched produced `stale=0 unchanged=5340` and wrote nothing.
        "bot_participant_count": m.bot_participant_count,
        "dial_in_participant_count": m.dial_in_participant_count,
        "duplicate_row_count": m.duplicate_row_count,
        "unmapped_row_count": m.unmapped_row_count,
        "project_uids": m.project_uids,
    }


async def list_recordings(settings: Settings) -> tuple[list[dict[str, Any]], bool, dict]:
    """The recordings this run may tell anyone about, whether the listing was
    windowed, and counts. Restricted recordings leave here only with
    `SKIP_RESTRICTED` off."""
    counts: dict[str, int] = {}
    async with GrainClient(settings.grain_token,
                           base_url=settings.grain_base_url,
                           api_version=settings.grain_api_version) as grain:
        # Proves the credential before anything depends on it. A 401 here is
        # unambiguous; a 401 four calls later reads as a rate limit.
        users = await grain.users()
        log.info("authenticated", workspace_users=len(users),
                 api_version=settings.grain_api_version)

        window = settings.window_start()
        if window:
            log.info("windowed listing", after=window,
                     lookback_days=settings.lookback_days or None)
        else:
            log.info("full listing — the sweep that can announce a deletion")
        nodes = await grain.recordings(since=window)

    skipped_restricted = 0
    kept: list[dict[str, Any]] = []
    for node in nodes:
        if not node.get("id"):
            log.warning("recording with no id — skipped")
            continue
        if settings.skip_restricted and (node.get("share_state") == "restricted"):
            # The source narrowed this recording's audience to named people;
            # Mind's audience is the organisation. Sending it anyway is the
            # deployment's decision (config.py, `skip_restricted`).
            skipped_restricted += 1
            continue
        kept.append(node)
    counts["listed"] = len(kept)
    if skipped_restricted:
        log.info("restricted recordings skipped", n=skipped_restricted)
        counts["restricted skipped"] = skipped_restricted
    return kept, bool(window), counts


async def run(settings: Settings, stream: Any, *, dry_run: bool = True) -> dict[str, int]:
    """One run: list Grain, then publish and remember what changed (`stream.Stream`).

    `dry_run` plans against the stream's state and reports, publishing and
    remembering nothing.
    """
    settings.require_credentials()
    kept, windowed, counts = await list_recordings(settings)
    now = datetime.now(UTC)
    counts.update(stream.run(settings, kept, full_listing=not windowed, now=now,
                             dry_run=dry_run))
    return counts
