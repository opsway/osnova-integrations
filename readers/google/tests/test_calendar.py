"""The calendar lane: selection, change kinds, dedupe, recurrence, reminders."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from google_reader import calendar_events as ce
from google_reader.calendar_state import CalendarMailbox
from google_reader.calendar_sync import CalendarSync
from google_reader.config import Settings
from google_reader.gcalendar import ChangeSet, SyncTokenExpired
from google_reader.state import MailboxState

A = "vlee@example.com"
B = "timul@example.com"


def at(hours: float, *, minutes: float = 0) -> str:
    t = datetime.now(UTC) + timedelta(hours=hours, minutes=minutes)
    return t.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


# One fixed "two days from now", so two reads of the same event compare equal
# even when a test straddles a second.
BASE = at(48)


def ev(
    event_id: str,
    *,
    ical: str | None = None,
    start: str | None = None,
    end: str | None = None,
    attendees: tuple[str, ...] = (A, "client@acme.com"),
    status: str = "confirmed",
    summary: str = "Kick-off",
    description: str | None = "Agenda: scope",
    **extra,
) -> dict:
    start = start or BASE
    end = end or (
        datetime.fromisoformat(start.replace("Z", "+00:00")) + timedelta(hours=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    item = {
        "id": event_id,
        "iCalUID": ical or f"{event_id}@google.com",
        "status": status,
        "summary": summary,
        "start": {"dateTime": start, "timeZone": "Europe/Berlin"},
        "end": {"dateTime": end, "timeZone": "Europe/Berlin"},
        "organizer": {"email": A, "displayName": "Vince"},
        "attendees": [{"email": a, "responseStatus": "accepted"} for a in attendees],
        "htmlLink": f"https://www.google.com/calendar/event?eid={event_id}",
        "updated": at(0),
    }
    if description is not None:
        item["description"] = description
    item.update(extra)
    return item


class FakeCalendar:
    def __init__(self) -> None:
        # mailbox -> list of ChangeSets returned in order (incremental)
        self.full: dict[str, list[dict]] = {}
        self.incremental: dict[str, list[ChangeSet | Exception]] = {}
        self.upcoming: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str]] = []
        self.token_seq = 0

    def _token(self) -> str:
        self.token_seq += 1
        return f"tok{self.token_seq}"

    async def list_changes(self, user, *, sync_token=None, time_min=None):
        if sync_token:
            self.calls.append(("incremental", user))
            queue = self.incremental.get(user) or []
            nxt = queue.pop(0) if queue else ChangeSet([], None)
            if isinstance(nxt, Exception):
                raise nxt
            return ChangeSet(nxt.items, nxt.next_sync_token or self._token())
        self.calls.append(("full", user))
        assert time_min is not None, "a full sync must start from now"
        return ChangeSet(list(self.full.get(user, [])), self._token())

    async def upcoming_instances(self, user, *, time_min, time_max):
        self.calls.append(("upcoming", user))
        return list(self.upcoming.get(user, []))


class FakeCalendarStore:
    def __init__(self) -> None:
        self.mailboxes: dict[str, CalendarMailbox] = {}
        self.ids: dict[tuple[str, str], str] = {}
        self.meetings: dict[str, dict] = {}
        self.markers: set[str] = set()
        self.resyncs: list[str] = []

    async def get_mailbox(self, email):
        return self.mailboxes.get(email, CalendarMailbox(email=email))

    async def save_mailbox(self, email, *, sync_token, full_sync=False):
        self.mailboxes[email] = CalendarMailbox(email=email, sync_token=sync_token, seeded=True)

    async def record_resync(self, email):
        self.resyncs.append(email)

    async def get_ical_uids(self, email, event_ids):
        return {i: self.ids[(email, i)] for i in event_ids if (email, i) in self.ids}

    async def put_ical_uids(self, email, mapping):
        for k, v in mapping.items():
            self.ids[(email, k)] = v

    async def get_snapshot(self, key_hash):
        return self.meetings.get(key_hash)

    async def put_snapshot(self, key_hash, snapshot):
        self.meetings[key_hash] = snapshot

    async def reminded(self, marker):
        return marker in self.markers

    async def mark_reminded(self, marker):
        self.markers.add(marker)


class FakeCalPublisher:
    def __init__(self) -> None:
        self.records: list = []
        self.fail = False

    async def publish_calendar(self, records):
        if self.fail:
            raise RuntimeError("pubsub down")
        self.records.extend(records)
        return len(records)


@pytest.fixture
def cal_settings() -> Settings:
    return Settings(
        identity_project_id="test-ident",
        reader_sa_email="mail-reader@test-ident.iam.gserviceaccount.com",
        topic_project_id="test-graph",
        gmail_push_topic="projects/test-ident/topics/gmail-changes",
        workspace_domain="example.com",
        directory_admin_email="admin@example.com",
        monitored_mailboxes=f"{A},{B}",
        excluded_mailboxes="tacc@example.com",
        calendar_enabled=True,
    )


@pytest.fixture
def world(cal_settings, fake_state):
    for m in (A, B):
        fake_state.docs[m] = MailboxState(email=m, status="active", history_id="1")
    cal, store, pub = FakeCalendar(), FakeCalendarStore(), FakeCalPublisher()
    sync = CalendarSync(cal, store, pub, fake_state, cal_settings)
    return sync, cal, store, pub


async def seeded(sync, cal, store, mailbox=A, items=()):
    """Run the silent first sync of a mailbox with what is already on its calendar.

    The `baseline` records it publishes are for the graph and are
    cleared here, so each test sees only what follows the seed.
    """
    cal.full[mailbox] = list(items)
    result = await sync.sync_mailbox(mailbox)
    assert result.seeded
    assert {r.kind for r in sync.publisher.records} <= {"baseline"}
    sync.publisher.records.clear()
    return result


def kinds(pub) -> list[str]:
    return [r.kind for r in pub.records]


# What osnova-connector forwards to Mind: the kinds of #125, never `past`.
MIND_KINDS = {"created", "moved", "cancelled", "attendees", "description", "starting_soon"}


def announced(pub) -> list[str]:
    """The records Mind gets, as the connector filters them."""
    return [r.kind for r in pub.records if r.kind in MIND_KINDS and not r.past]


# -- first run ---------------------------------------------------------------


async def test_first_sync_is_a_silent_seed_from_now(world):
    sync, cal, store, pub = world
    cal.full[A] = [ev("e1"), ev("e2")]
    result = await sync.sync_mailbox(A)
    assert result.seeded
    assert announced(pub) == [], "go-live must not announce every existing meeting"
    assert cal.calls == [("full", A)]
    assert store.mailboxes[A].sync_token and store.mailboxes[A].seeded
    assert len(store.meetings) == 2


async def test_the_seed_says_once_what_is_already_there_for_the_graph(world):
    """One `baseline` per meeting not yet known: the graph's starting state."""
    sync, cal, store, pub = world
    cal.full[A] = [ev("e1"), ev("shared", ical="s@acme.com")]
    cal.full[B] = [ev("shared-in-b", ical="s@acme.com")]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(B)
    assert kinds(pub) == ["baseline", "baseline"], "a meeting on two calendars, one baseline"
    assert {r.version for r in pub.records} == {"baseline"}
    assert announced(pub) == []
    assert all(r.attendees and r.title for r in pub.records), "the full state, not a diff"


async def test_next_sync_is_incremental_and_announces_a_new_meeting(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([ev("e1")], None)]
    result = await sync.sync_mailbox(A)
    assert cal.calls[-1] == ("incremental", A)
    assert kinds(pub) == ["created"]
    assert result.published == 1
    r = pub.records[0]
    assert r.ical_uid == "e1@google.com"
    assert r.key == "e1@google.com"
    assert r.title == "Kick-off"
    assert r.start.time_zone == "Europe/Berlin"
    assert r.organizer.email == A
    assert {a.email for a in r.attendees} == {A, "client@acme.com"}
    assert r.description == "Agenda: scope"
    assert r.html_link and r.mailbox == A


# -- selection ---------------------------------------------------------------


async def test_solo_block_is_sent(world):
    """All events, not only meetings with others (decision 2026-10-30)."""
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([ev("solo", attendees=(), summary="Prep")], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["created"]
    assert pub.records[0].attendees == []


@pytest.mark.parametrize("visibility", ["private", "confidential"])
async def test_private_events_never_leave_and_stay_private(world, visibility):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([ev("p1", visibility=visibility)], None)]
    first = await sync.sync_mailbox(A)
    assert pub.records == [], "never said, so nothing to withdraw either"
    assert first.skipped["private"] == 1
    snap = store.meetings[ce.key_hash("p1@google.com")]
    assert snap == {"private": True, "by": [A]}, "a private meeting's content must not be kept"
    # The owner makes it default again later: from then on it is a new meeting.
    cal.incremental[A] = [ChangeSet([ev("p1", start=at(72))], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["created"]


async def test_private_in_one_mailbox_is_private_in_all(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, A)
    await seeded(sync, cal, store, B)
    cal.incremental[A] = [ChangeSet([ev("m", visibility="private")], None)]
    cal.incremental[B] = [ChangeSet([ev("m-copy-in-b", ical="m@google.com")], None)]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(B)
    assert pub.records == []


@pytest.mark.parametrize("event_type", ["outOfOffice", "focusTime", "workingLocation"])
async def test_availability_events_are_not_sent(world, event_type):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([ev("x", eventType=event_type, attendees=())], None)]
    result = await sync.sync_mailbox(A)
    assert pub.records == []
    assert result.skipped[event_type] == 1


async def test_a_cancelled_availability_block_is_not_sent_either(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [
        ChangeSet([ev("ooo", eventType="outOfOffice", attendees=())], None),
        ChangeSet([{"id": "ooo", "status": "cancelled"}], None),
    ]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    assert pub.records == []


async def test_a_meeting_already_over_is_published_for_the_graph_only(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([ev("old", start=at(-5))], None)]
    await sync.sync_mailbox(A)
    assert announced(pub) == [], "Mind is told nothing about a meeting already over"
    assert kinds(pub) == ["created"] and pub.records[0].past
    h = ce.key_hash("old@google.com")
    assert h not in store.meetings, "the live baseline is not touched"
    assert ce.past_key(h) in store.meetings


async def test_a_change_after_a_meeting_ended_leaves_minds_baseline_alone(world):
    """Mind's diffs keep the baseline they had before past changes were published."""
    sync, cal, store, pub = world
    live = ev("m", start=at(48))
    await seeded(sync, cal, store, items=[live])
    h = ce.key_hash("m@google.com")
    before = dict(store.meetings[h])
    renamed_after = ev("m", start=at(-3), summary="Renamed")
    cal.incremental[A] = [ChangeSet([renamed_after], None)]
    await sync.sync_mailbox(A)
    assert all(r.past for r in pub.records)
    assert store.meetings[h] == before
    assert store.meetings[ce.past_key(h)]["title"] == "Renamed"


async def test_a_meeting_turned_private_forgets_its_past_snapshot_too(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [
        ChangeSet([ev("p", start=at(-5))], None),
        ChangeSet([ev("p", start=at(-5), visibility="private")], None),
    ]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    h = ce.key_hash("p@google.com")
    assert store.meetings[ce.past_key(h)] == {"private": True, "by": [A]}
    # It was said to the graph (as `past`), so the graph is told to stop.
    assert kinds(pub)[-1] == "withdrawn"


# -- each change kind --------------------------------------------------------


async def test_each_change_kind(world):
    sync, cal, store, pub = world
    base = ev("k1")
    await seeded(sync, cal, store, items=[base])

    later = at(50)
    moved = ev("k1", start=later)
    more = ev("k1", start=later, attendees=(A, "client@acme.com", "new@acme.com"))
    agenda = ev(
        "k1", start=later, attendees=(A, "client@acme.com", "new@acme.com"),
        description="Agenda: scope, budget",
    )
    cancelled = {"id": "k1", "status": "cancelled"}  # all an incremental sync may say
    cal.incremental[A] = [ChangeSet([x], None) for x in (moved, more, agenda, cancelled)]
    for _ in range(4):
        await sync.sync_mailbox(A)

    assert kinds(pub) == ["moved", "attendees", "description", "cancelled"]
    mv, att, desc, cxl = pub.records
    assert mv.previous_start.date_time == base["start"]["dateTime"]
    assert mv.start.date_time == moved["start"]["dateTime"]
    assert att.attendees_added == ["new@acme.com"] and att.attendees_removed == []
    assert desc.description == "Agenda: scope, budget"
    assert cxl.title == "Kick-off", "a cancellation still says which meeting it was"
    assert cxl.start.date_time == moved["start"]["dateTime"]
    assert cxl.description is None


async def test_rsvp_or_title_alone_is_published_for_the_graph_not_for_mind(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, items=[ev("r1")])
    rsvp = ev("r1")
    rsvp["attendees"][1]["responseStatus"] = "declined"
    renamed = ev("r1", summary="Renamed")
    renamed["attendees"][1]["responseStatus"] = "declined"
    cal.incremental[A] = [ChangeSet([rsvp], None), ChangeSet([renamed], None)]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["responses", "retitled"]
    assert announced(pub) == [], "Mind sees what it saw before"
    said = {a.email: a.response for a in pub.records[0].attendees}
    assert said["client@acme.com"] == "declined"
    assert pub.records[1].title == "Renamed"


async def test_a_new_organizer_is_a_change_for_the_graph(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, items=[ev("o1")])
    cal.incremental[A] = [ChangeSet([ev("o1", organizer={"email": B})], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["organizer"] and announced(pub) == []
    assert pub.records[0].organizer.email == B


async def test_the_recorder_bot_travels_as_an_attendee(world):
    """The graph's `recorderInvited` reads it from the attendee list."""
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [
        ChangeSet([ev("g1", attendees=(A, "client@acme.com", "meet-5@capture.grain.com"))], None)
    ]
    await sync.sync_mailbox(A)
    assert "meet-5@capture.grain.com" in {a.email for a in pub.records[0].attendees}


async def test_two_changes_at_once_are_two_records(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, items=[ev("t1")])
    cal.incremental[A] = [ChangeSet([ev("t1", start=at(30), description="New")], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["moved", "description"]


async def test_cancelled_then_restored_is_created_again(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, items=[ev("c1")])
    cal.incremental[A] = [
        ChangeSet([{"id": "c1", "status": "cancelled"}], None),
        ChangeSet([ev("c1")], None),
    ]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["cancelled", "created"]
    assert pub.records[1].version.startswith("restored-")


async def test_a_cancellation_never_seen_says_nothing(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([{"id": "ghost", "status": "cancelled"}], None)]
    result = await sync.sync_mailbox(A)
    assert pub.records == []
    assert result.skipped["unknown"] == 1


# -- dedupe across attendees -------------------------------------------------


async def test_the_same_change_in_every_attendees_calendar_is_published_once(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, A, [ev("a-id", ical="shared@acme.com")])
    await seeded(sync, cal, store, B, [ev("b-id", ical="shared@acme.com")])
    later = at(60)
    cal.incremental[A] = [ChangeSet([ev("a-id", ical="shared@acme.com", start=later)], None)]
    cal.incremental[B] = [ChangeSet([ev("b-id", ical="shared@acme.com", start=later)], None)]
    await sync.run()
    assert kinds(pub) == ["moved"], "eight attendees, one move"


async def test_concurrent_copies_carry_the_same_identity(world):
    """If two copies race past the snapshot, the consumer still sees one change."""
    sync, cal, store, pub = world
    old = ce.snapshot(ev("x", ical="s@acme.com"), "example.com", 1000)
    new = ce.snapshot(ev("y", ical="s@acme.com", start=at(70)), "example.com", 1000)
    a = ce.record(kind="moved", item=ev("x"), key="s@acme.com", ical_uid="s@acme.com",
                  old=old, new=new, mailbox=A, domain="example.com", max_chars=1000)
    b = ce.record(kind="moved", item=ev("y"), key="s@acme.com", ical_uid="s@acme.com",
                  old=old, new=new, mailbox=B, domain="example.com", max_chars=1000)
    assert (a.key_hash, a.kind, a.version) == (b.key_hash, b.kind, b.version)


# -- recurring ---------------------------------------------------------------


def series(event_id="standup", **kw) -> dict:
    return ev(
        event_id,
        summary="Stand-up",
        attendees=(A, B),
        recurrence=["RRULE:FREQ=DAILY"],
        **kw,
    )


def occurrence(series_item: dict, day: int, **kw) -> dict:
    """An exception of the series: Google's id is <series>_<original start>."""
    original = datetime.fromisoformat(series_item["start"]["dateTime"].replace("Z", "+00:00"))
    original += timedelta(days=day)
    orig = original.strftime("%Y-%m-%dT%H:%M:%SZ")
    item = ev(
        f"{series_item['id']}_{original.strftime('%Y%m%dT%H%M%SZ')}",
        ical=series_item["iCalUID"],
        summary=series_item["summary"],
        attendees=tuple(a["email"] for a in series_item["attendees"]),
        start=kw.pop("start", orig),
        recurringEventId=series_item["id"],
        originalStartTime={"dateTime": orig, "timeZone": "Europe/Berlin"},
        **kw,
    )
    return item


async def test_a_new_series_is_one_record(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([series()], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["created"]
    assert pub.records[0].recurring and pub.records[0].recurrence == ["RRULE:FREQ=DAILY"]


async def test_one_occurrence_moved_is_one_record_about_that_occurrence(world):
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    moved = occurrence(s, 3, start=at(48 + 72 + 2))
    cal.incremental[A] = [ChangeSet([moved], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["moved"], "baseline is the series at its slot, so only the move"
    r = pub.records[0]
    assert r.key == f"{s['iCalUID']}@{ce.canonical(moved['originalStartTime'])}"
    assert r.series_hash == ce.key_hash(s["iCalUID"])
    assert r.key_hash != r.series_hash
    assert r.previous_start.date_time == moved["originalStartTime"]["dateTime"]


async def test_an_occurrence_with_only_an_rsvp_is_silent_to_mind(world):
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    only_rsvp = occurrence(s, 2)
    only_rsvp["attendees"][1]["responseStatus"] = "declined"
    cal.incremental[A] = [ChangeSet([only_rsvp], None)]
    await sync.sync_mailbox(A)
    assert announced(pub) == []
    assert kinds(pub) == ["responses"], "the graph needs who declined that one day"
    r = pub.records[0]
    assert r.event_id == only_rsvp["id"]
    assert r.recurring_event_id == s["id"]
    assert r.original_start.date_time == only_rsvp["originalStartTime"]["dateTime"]


async def test_one_occurrence_cancelled_is_cancelled_for_that_day_only(world):
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    occ = occurrence(s, 4)
    gone = {
        "id": occ["id"],
        "status": "cancelled",
        "recurringEventId": s["id"],
        "originalStartTime": occ["originalStartTime"],
    }
    cal.incremental[A] = [ChangeSet([gone], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["cancelled"]
    r = pub.records[0]
    assert r.title == "Stand-up"
    assert r.start.date_time == occ["originalStartTime"]["dateTime"]
    assert r.key.endswith(ce.canonical(occ["originalStartTime"]))
    # The series itself is untouched.
    assert store.meetings[ce.key_hash(s["iCalUID"])]["status"] == "confirmed"


async def test_the_whole_series_moved_is_one_record(world):
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    cal.incremental[A] = [ChangeSet([series(start=at(49))], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["moved"]


async def test_a_private_series_hides_its_occurrences(world):
    sync, cal, store, pub = world
    s = series(visibility="private")
    await seeded(sync, cal, store, items=[s])
    occ = occurrence(s, 1, start=at(80))
    occ.pop("visibility", None)
    cal.incremental[A] = [ChangeSet([occ], None)]
    await sync.sync_mailbox(A)
    assert pub.records == []


# -- recovery ----------------------------------------------------------------


async def test_expired_sync_token_falls_back_to_a_full_sync_that_publishes_the_diff(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, items=[ev("g1"), ev("g2")])
    cal.incremental[A] = [SyncTokenExpired(410, "Gone")]
    cal.full[A] = [ev("g1"), ev("g2", start=at(90)), ev("g3")]
    result = await sync.sync_mailbox(A)
    assert result.resynced and store.resyncs == [A]
    assert sorted(kinds(pub)) == ["created", "moved"], "only what differs, nothing repeated"
    assert store.mailboxes[A].sync_token


async def test_the_token_is_kept_when_publishing_fails(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    token = store.mailboxes[A].sync_token
    cal.incremental[A] = [ChangeSet([ev("f1")], None)]
    pub.fail = True
    with pytest.raises(RuntimeError):
        await sync.sync_mailbox(A)
    assert store.mailboxes[A].sync_token == token, "a failed publish must be read again"
    assert ce.key_hash("f1@google.com") not in store.meetings


async def test_out_of_scope_mailbox_is_never_read(world, fake_state):
    sync, cal, store, pub = world
    fake_state.docs["tacc@example.com"] = MailboxState(email="tacc@example.com", status="active")
    result = await sync.sync_mailbox("tacc@example.com")
    assert result.skipped == Counter({"out of scope": 1})
    assert cal.calls == []
    assert "tacc@example.com" not in await sync.in_scope_mailboxes()


# -- starting soon -----------------------------------------------------------


def soon(event_id: str, minutes: float = 28, **kw) -> dict:
    return ev(event_id, start=at(0, minutes=minutes), **kw)


async def test_starting_soon_is_sent_once(world):
    sync, cal, store, pub = world
    cal.upcoming[A] = [soon("s1")]
    cal.upcoming[B] = [soon("s1-in-b", ical="s1@google.com")]
    assert await sync.reminders(A) == 1
    assert await sync.reminders(A) == 0, "the next cron run must not repeat it"
    assert await sync.reminders(B) == 0, "nor the next attendee's calendar"
    assert kinds(pub) == ["starting_soon"]
    assert pub.records[0].version == ce.compact(cal.upcoming[A][0]["start"])


async def test_starting_soon_only_inside_the_lead_time(world):
    sync, cal, store, pub = world
    cal.upcoming[A] = [soon("far", minutes=50), soon("started", minutes=-5)]
    assert await sync.reminders(A) == 0


async def test_moved_meeting_is_reminded_at_its_new_time(world):
    sync, cal, store, pub = world
    cal.upcoming[A] = [soon("mv", minutes=20)]
    await sync.reminders(A)
    cal.upcoming[A] = [soon("mv", minutes=29)]
    await sync.reminders(A)
    assert kinds(pub) == ["starting_soon", "starting_soon"]
    assert pub.records[0].version != pub.records[1].version


@pytest.mark.parametrize(
    "extra",
    [
        {"visibility": "private"},
        {"visibility": "confidential"},
        {"eventType": "focusTime"},
        {"status": "cancelled"},
    ],
)
async def test_no_reminder_for_what_is_never_sent(world, extra):
    sync, cal, store, pub = world
    cal.upcoming[A] = [soon("n1", **extra)]
    assert await sync.reminders(A) == 0


async def test_no_reminder_for_an_all_day_event(world):
    sync, cal, store, pub = world
    day = (datetime.now(UTC) + timedelta(minutes=20)).date().isoformat()
    item = ev("allday")
    item["start"], item["end"] = {"date": day}, {"date": day}
    cal.upcoming[A] = [item]
    assert await sync.reminders(A) == 0


def expanded(series_id: str, minutes: float, *, attendees, moved_by: float = 0) -> dict:
    """An occurrence as singleEvents=true returns it."""
    original = at(0, minutes=minutes - moved_by)
    return ev(
        f"{series_id}_x",
        ical=f"{series_id}@google.com",
        start=at(0, minutes=minutes),
        attendees=attendees,
        recurringEventId=series_id,
        originalStartTime={"dateTime": original, "timeZone": "Europe/Berlin"},
    )


async def test_routine_internal_occurrence_gets_no_reminder(world):
    """The anti-flood rule: a daily internal stand-up is not news every day."""
    sync, cal, store, pub = world
    cal.upcoming[A] = [expanded("standup", 25, attendees=(A, B))]
    assert await sync.reminders(A) == 0


async def test_recurring_with_an_external_attendee_is_reminded(world):
    sync, cal, store, pub = world
    cal.upcoming[A] = [expanded("weekly-client", 25, attendees=(A, "pm@client.com"))]
    assert await sync.reminders(A) == 1
    assert pub.records[0].key.startswith("weekly-client@google.com@")


async def test_recurring_internal_moved_off_its_slot_is_reminded(world):
    sync, cal, store, pub = world
    cal.upcoming[A] = [expanded("standup", 25, attendees=(A, B), moved_by=120)]
    assert await sync.reminders(A) == 1


async def test_reminder_respects_a_series_private_elsewhere(world):
    sync, cal, store, pub = world
    store.meetings[ce.key_hash("weekly-client@google.com")] = {"private": True}
    cal.upcoming[A] = [expanded("weekly-client", 25, attendees=(A, "pm@client.com"))]
    assert await sync.reminders(A) == 0


# -- the whole cron ----------------------------------------------------------


async def test_run_summarises_and_survives_one_failing_mailbox(world):
    sync, cal, store, pub = world

    async def boom(user, **kw):
        if user == B:
            raise RuntimeError("calendar down")
        return ChangeSet([], "t")

    cal.list_changes = boom
    summary = await sync.run()
    assert summary["mailboxes"] == 2
    assert summary["failed"] == 1


async def test_cron_endpoint_is_off_unless_enabled():
    from google_reader import app as appmod

    appmod.deps.calendar = None
    assert await appmod.cron_calendar_sync(caller="test") == {"enabled": False}


# -- review fixes ------------------------------------------------------------


async def test_an_occurrence_published_before_its_series_went_private_stays_hidden(world):
    """The series' private mark wins even over an occurrence with a snapshot of its own."""
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    moved = occurrence(s, 3, start=at(48 + 72 + 2))
    cal.incremental[A] = [ChangeSet([moved], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["moved"]
    pub.records.clear()

    cal.incremental[A] = [ChangeSet([series(visibility="private")], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["withdrawn"]
    pub.records.clear()

    moved_again = occurrence(s, 3, start=at(48 + 72 + 4))
    moved_again.pop("visibility", None)
    gone = {
        "id": moved["id"],
        "status": "cancelled",
        "recurringEventId": s["id"],
        "originalStartTime": moved["originalStartTime"],
    }
    cal.incremental[A] = [ChangeSet([moved_again], None), ChangeSet([gone], None)]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    assert pub.records == [], "nothing about a now-private series may leave"


async def test_a_late_first_sync_does_not_swallow_a_change_seen_live_elsewhere(world):
    """B's silent seed must not overwrite the snapshot A's live sync diffs against."""
    sync, cal, store, pub = world
    await seeded(sync, cal, store, mailbox=A, items=[ev("m1")])
    moved = ev("m1", start=at(70))
    # B is added later and seeds while the move is still waiting in A's sync.
    await seeded(sync, cal, store, mailbox=B, items=[moved])
    assert pub.records == []
    cal.incremental[A] = [ChangeSet([moved], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["moved"]


async def test_no_reminder_for_a_mailbox_that_left_scope(world, fake_state):
    sync, cal, store, pub = world
    gone = "tacc@example.com"
    fake_state.docs[gone] = MailboxState(email=gone, status="active")
    cal.upcoming[gone] = [soon("x1")]
    assert await sync.reminders(gone) == 0
    assert cal.calls == [], "the scope gate is ahead of every Calendar call"
    assert pub.records == []


# -- withdrawn ---------------------------------------------------------------

CONTENT = (
    "title", "start", "end", "previous_start", "previous_end", "organizer", "location",
    "conference_link", "description", "html_link", "visibility", "event_type",
)


def assert_contentless(r):
    for f in CONTENT:
        assert getattr(r, f) is None, f
    assert r.attendees == [] and r.rooms == [] and r.recurrence == []
    assert r.attendees_added == [] and r.attendees_removed == []
    assert not r.all_day and not r.description_truncated
    dumped = r.model_dump_json()
    for leak in ("Kick-off", "Stand-up", "Agenda", "client@acme.com", "Vince"):
        assert leak not in dumped


async def test_a_meeting_made_private_after_it_was_said_is_withdrawn_without_content(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store)
    cal.incremental[A] = [ChangeSet([ev("w1")], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["created"]
    pub.records.clear()

    hidden = ev("w1", visibility="private")
    cal.incremental[A] = [ChangeSet([hidden], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["withdrawn"]
    r = pub.records[0]
    assert_contentless(r)
    assert r.key == "w1@google.com" and r.key_hash == ce.key_hash("w1@google.com")
    assert r.series_hash == r.key_hash and r.event_id == "w1" and r.mailbox == A
    assert r.version == "withdrawn" and r.status == "withdrawn"
    assert r.updated is not None, "the subscriber orders by it"


async def test_withdrawn_is_said_once_however_many_copies_hide_it(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, A, items=[ev("w2", attendees=(A, B))])
    await seeded(sync, cal, store, B, items=[ev("w2", attendees=(A, B))])
    cal.incremental[A] = [ChangeSet([ev("w2", visibility="private")], None)] * 2
    cal.incremental[B] = [ChangeSet([ev("w2", visibility="private")], None)]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(B)
    assert kinds(pub) == ["withdrawn"]
    assert store.meetings[ce.key_hash("w2@google.com")] == {"private": True, "by": sorted([A, B])}


async def test_one_occurrence_made_private_withdraws_that_occurrence_only(world):
    """It was said as part of its series, so the subscriber must skip that day."""
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    occ = occurrence(s, 2, visibility="private")
    cal.incremental[A] = [ChangeSet([occ], None)]
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["withdrawn"]
    r = pub.records[0]
    # The original start is part of the occurrence's key, not content.
    assert r.original_start.date_time == occ["originalStartTime"]["dateTime"]
    assert r.key == f"{s['iCalUID']}@{ce.canonical(occ['originalStartTime'])}"
    assert r.series_hash == ce.key_hash(s["iCalUID"]) and r.recurring
    assert_contentless(r)


async def test_a_meeting_hidden_in_another_mailbox_is_not_revealed_by_this_one(world):
    sync, cal, store, pub = world
    await seeded(sync, cal, store, A, items=[ev("w3", attendees=(A, B))])
    await seeded(sync, cal, store, B, items=[ev("w3", attendees=(A, B))])
    cal.incremental[A] = [ChangeSet([ev("w3", attendees=(A, B), visibility="private")], None)]
    cal.incremental[B] = [ChangeSet([ev("w3", attendees=(A, B), start=at(60))], None)]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(B)
    assert kinds(pub) == ["withdrawn"], "B's public copy cannot undo A's private one"


async def test_a_private_occurrence_made_public_again_is_created(world):
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    cal.incremental[A] = [
        ChangeSet([occurrence(s, 2, visibility="private")], None),
        ChangeSet([occurrence(s, 2)], None),
    ]
    await sync.sync_mailbox(A)
    await sync.sync_mailbox(A)
    assert kinds(pub) == ["withdrawn", "created"]


async def test_a_withdrawn_occurrence_names_its_series_for_the_graph(world):
    sync, cal, store, pub = world
    s = series()
    await seeded(sync, cal, store, items=[s])
    occ = occurrence(s, 2, visibility="private")
    cal.incremental[A] = [ChangeSet([occ], None)]
    await sync.sync_mailbox(A)
    withdrawn = [r for r in pub.records if r.kind == "withdrawn"]
    assert len(withdrawn) == 1
    r = withdrawn[0]
    assert r.recurring_event_id == s["id"] and r.event_id == occ["id"] and not r.past
    assert r.title is None and r.attendees == [] and r.start is None
