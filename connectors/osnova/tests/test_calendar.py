"""google-reader's calendar records as OSNOVA events."""

from __future__ import annotations

import json
import re

import httpx
import respx

from osnova_connector import gcal
from osnova_connector.app import handle
from test_connector import OBSERVE, S, push

UID = re.compile(r"^[a-z][a-z0-9-]*(?::[^:\s]+){2,}$")


def rec(**over) -> dict:
    """A CalendarRecord as the reader serialises it (model_dump_json)."""
    return {
        "kind": "moved",
        "version": "20261104T130000Z-a1b2c3",
        "key": "kickoff-123@google.com",
        "key_hash": "000000000000000000000000",
        "ical_uid": "kickoff-123@google.com",
        "series_hash": "000000000000000000000000",
        "recurring": False,
        "recurrence": [],
        "original_start": None,
        "mailbox": "vlee@example.com",
        "event_id": "abc123",
        "html_link": "https://www.google.com/calendar/event?eid=abc",
        "status": "confirmed",
        "title": "Acme kick-off",
        "start": {
            "date_time": "2026-11-04T14:00:00+01:00",
            "date": None,
            "time_zone": "Europe/Berlin",
        },
        "end": {
            "date_time": "2026-11-04T15:00:00+01:00",
            "date": None,
            "time_zone": "Europe/Berlin",
        },
        "all_day": False,
        "previous_start": {
            "date_time": "2026-11-03T10:00:00+01:00",
            "date": None,
            "time_zone": "Europe/Berlin",
        },
        "previous_end": {
            "date_time": "2026-11-03T11:00:00+01:00",
            "date": None,
            "time_zone": "Europe/Berlin",
        },
        "organizer": {
            "email": "vlee@example.com",
            "name": "Vince",
            "organizer": True,
            "internal": True,
            "optional": False,
            "response": None,
        },
        "attendees": [
            {
                "email": "vlee@example.com",
                "name": "Vince",
                "response": "accepted",
                "optional": False,
                "organizer": True,
                "internal": True,
            },
            {
                "email": "Pm@Acme.com",
                "name": "Petra",
                "response": "needsAction",
                "optional": True,
                "organizer": False,
                "internal": False,
            },
        ],
        "attendees_added": [],
        "attendees_removed": [],
        "rooms": ["Room 2"],
        "location": "Kraków office",
        "conference_link": "https://meet.google.com/abc-defg-hij",
        "description": "Agenda: scope, budget",
        "description_truncated": False,
        "visibility": None,
        "event_type": "default",
        "updated": "2026-10-30T09:00:00Z",
        "observed_at": "2026-10-30T09:00:05Z",
        "schema_version": 1,
        **over,
    }


class TestMapping:
    def test_a_move(self):
        e = gcal.to_event(rec(), "opsway")
        assert e["id"] == "gcal:000000000000000000000000:moved:20261104T130000Z-a1b2c3"
        assert e["source"] == "calendar" and e["type"] == "meeting.moved"
        assert e["title"] == "Meeting Acme kick-off moved to Wed 4 Nov 14:00"
        assert e["t"] == "2026-10-30T09:00:00Z"
        assert "When: Wed 4 Nov 2026, 14:00–15:00 (Europe/Berlin)" in e["summary"]
        assert "Was: Tue 3 Nov 2026, 10:00–11:00 (Europe/Berlin)" in e["summary"]
        assert "Organizer: Vince <vlee@example.com>" in e["summary"]
        assert "Petra <Pm@Acme.com> (needsAction, optional)" in e["summary"]
        assert "Where: Kraków office; Room 2" in e["summary"]
        assert "Video: https://meet.google.com/abc-defg-hij" in e["summary"]
        assert e["summary"].endswith("Agenda:\nAgenda: scope, budget")

    def test_refs_and_people_use_the_graph_uids(self):
        e = gcal.to_event(rec(), "opsway")
        assert e["refs"] == [
            {"uid": "gcal:opsway:event:000000000000000000000000", "label": "Acme kick-off"}
        ]
        assert [(p["uid"], p["part"]) for p in e["people"]] == [
            ("email:opsway:vlee@example.com", "organizer"),
            ("email:opsway:pm@acme.com", "optional"),
        ], "the email mapping's form, lower-cased, organizer once"
        for uid in [r["uid"] for r in e["refs"]] + [p["uid"] for p in e["people"]]:
            assert UID.match(uid), uid

    def test_each_kind_has_its_title(self):
        titles = {
            k: gcal.to_event(rec(kind=k, **extra), "opsway")["title"]
            for k, extra in [
                ("created", {}),
                ("cancelled", {"status": "cancelled"}),
                (
                    "attendees",
                    {"attendees_added": ["new@acme.com"], "attendees_removed": ["old@acme.com"]},
                ),
                ("description", {}),
                ("starting_soon", {"observed_at": "2026-11-04T12:31:00Z"}),
            ]
        }
        assert titles == {
            "created": "Meeting Acme kick-off scheduled for Wed 4 Nov 14:00",
            "cancelled": "Meeting Acme kick-off on Wed 4 Nov 14:00 cancelled",
            "attendees": "Meeting Acme kick-off: attendees changed (+new@acme.com, −old@acme.com)",
            "description": "Meeting Acme kick-off: agenda updated",
            "starting_soon": "Acme kick-off starts in 29 min",
        }

    def test_starting_soon_is_dated_when_it_was_said(self):
        e = gcal.to_event(
            rec(
                kind="starting_soon", version="20261104T130000Z", observed_at="2026-11-04T12:31:00Z"
            ),
            "opsway",
        )
        assert e["t"] == "2026-11-04T12:31:00Z"
        assert e["id"] == "gcal:000000000000000000000000:starting_soon:20261104T130000Z"

    def test_a_solo_block_is_an_event_not_a_meeting(self):
        solo = rec(kind="created", attendees=[], organizer=None, title="Prep")
        e = gcal.to_event(solo, "opsway")
        assert e["title"] == "Event Prep scheduled for Wed 4 Nov 14:00"
        assert e["people"] == []

    def test_an_occurrence_meets_its_series(self):
        occ = rec(
            key="s@google.com@2026-11-04T13:00:00Z",
            key_hash="aaaa",
            series_hash="bbbb",
            recurring=True,
        )
        e = gcal.to_event(occ, "opsway")
        assert e["id"].startswith("gcal:aaaa:")
        assert e["refs"][0]["uid"] == "gcal:opsway:event:bbbb"

    def test_series_repeats_and_all_day(self):
        series = rec(kind="created", recurrence=["RRULE:FREQ=WEEKLY;BYDAY=WE"])
        assert "Repeats: FREQ=WEEKLY;BYDAY=WE" in gcal.to_event(series, "opsway")["summary"]
        allday = rec(
            kind="created",
            start={"date": "2026-11-04", "date_time": None},
            end={"date": "2026-11-05", "date_time": None},
        )
        e = gcal.to_event(allday, "opsway")
        assert e["title"].endswith("scheduled for Wed 4 Nov")
        assert "When: Wed 4 Nov (all day)" in e["summary"]

    def test_an_untitled_meeting_leaves_the_label_alone(self):
        e = gcal.to_event(rec(title=None), "opsway")
        assert e["refs"] == [{"uid": "gcal:opsway:event:000000000000000000000000"}]
        assert "(no title)" in e["title"]

    def test_never_private_or_availability(self):
        for over in (
            {"visibility": "private"},
            {"visibility": "confidential"},
            {"event_type": "outOfOffice"},
            {"event_type": "focusTime"},
            {"event_type": "workingLocation"},
        ):
            assert gcal.is_private(rec(**over))
            assert gcal.to_event(rec(**over), "opsway") is None
        assert not gcal.is_private(rec())

    def test_the_graphs_records_are_not_minds(self):
        """The reader publishes them for the graph; Mind sees what it saw in #125."""
        for kind in ("baseline", "retitled", "responses", "organizer"):
            assert gcal.for_graph_only(rec(kind=kind, version="v"))
            assert gcal.to_event(rec(kind=kind, version="v"), "opsway") is None
        for kind in gcal.KINDS:
            assert gcal.for_graph_only(rec(kind=kind, past=True))
            assert gcal.to_event(rec(kind=kind, past=True), "opsway") is None
            assert not gcal.for_graph_only(rec(kind=kind, past=False))
        # A record from before the field existed is not past.
        assert gcal.to_event(rec(), "opsway") is not None
        # The new additive fields change nothing else.
        assert gcal.to_event(rec(recurring_event_id="s", past=False), "opsway") == gcal.to_event(
            rec(), "opsway"
        )

    def test_not_a_calendar_record(self):
        assert gcal.to_event(rec(kind="weird"), "opsway") is None
        assert gcal.to_event(rec(key_hash=""), "opsway") is None


class TestPush:
    @respx.mock
    async def test_a_calendar_change_reaches_mind_private_never(self):
        e_id = "gcal:000000000000000000000000:moved:20261104T130000Z-a1b2c3"
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(202, json={"accepted": [e_id]})
        )
        assert await handle("calendar", push(rec(), gz=True), S) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)
        assert sent["events"][0]["id"] == e_id
        assert await handle("calendar", push(rec(visibility="private")), S) == (204, "private")
        assert await handle("calendar", push({"gmail_id": "x"}), S) == (
            204,
            "not a calendar record",
        )
        assert await handle("calendar", push(rec(kind="responses", version="x")), S) == (
            204,
            "graph only",
        )
        assert await handle("calendar", push(rec(kind="created", past=True)), S) == (
            204,
            "graph only",
        )
        assert route.call_count == 1


@respx.mock
async def test_a_withdrawn_meeting_never_reaches_mind():
    route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
    withdrawn = {
        "kind": "withdrawn", "version": "withdrawn", "key": "x@google.com",
        "key_hash": "000000000000000000000000", "ical_uid": "x@google.com",
        "series_hash": "000000000000000000000000", "mailbox": "vlee@example.com",
        "event_id": "x", "status": "withdrawn", "updated": "2026-10-30T10:00:00Z",
    }
    assert gcal.to_event(withdrawn, "opsway") is None
    assert await handle("calendar", push(withdrawn), S) == (204, "withdrawn")
    assert await handle("calendar", push(withdrawn, gz=True), S) == (204, "withdrawn")
    assert route.call_count == 0
