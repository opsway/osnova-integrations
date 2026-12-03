"""grain-sync's recording records as OSNOVA events."""

from __future__ import annotations

import hashlib
import json
import re

import httpx
import respx

from osnova_connector import grain
from osnova_connector.app import handle
from test_connector import OBSERVE, S, push

UID = re.compile(r"^[a-z][a-z0-9-]*(?::[^:\s]+){2,}$")
RID = "a1b2c3d4-0000-4000-8000-000000000001"


def rec(**over) -> dict:
    """A record as grain-sync's `stream.build_record` serialises it."""
    return {
        "schema_version": 1,
        "kind": "recorded",
        "recording_id": RID,
        "uid": f"grain:opsway:meeting:{RID}",
        "workspace": "opsway",
        "title": "Quarterly planning review",
        "started_at": "2026-10-29T14:00:00+00:00",
        "ended_at": "2026-10-29T14:45:00+00:00",
        "duration_ms": 2_700_000,
        "url": "https://grain.com/share/recording/a1b2c3d4/AbCdEfGh",
        "owner": {"name": "Victor Lee", "email": "vlee@example.com"},
        "recorders": [{"name": "Victor Lee", "email": "vlee@example.com"}],
        "participants": [
            {"name": "Victor Lee", "email": "vlee@example.com", "attended": True},
            {"name": "Jordan Doe", "email": "jdoe@example.com", "attended": True},
            {"name": "Kurt Gale", "email": "KurtG@acme.example", "attended": False},
        ],
        "unresolved_participants": ["Kurt"],
        "participant_scope": "external",
        "capture_source": "zoom",
        "share_state": "public",
        "sensitivity": "not_sensitive",
        "sensitivity_rules": [],
        "tags": ["ACMECD"],
        "ical_uid": "abc123@google.com",
        "scheduled_start": "2026-10-29T14:00:00Z",
        "scheduled_end": "2026-10-29T15:00:00Z",
        "summary": "They agreed the backorder flow.",
        "action_items": [
            {"text": "Send the estimate", "status": "pending"},
            {"text": "Book UAT", "assignee": {"name": "Kurt", "email": "kurtg@acme.example"}},
        ],
        "notes_version": "0123456789abcdef",
        "notes_first": False,
        "version": "v1",
        "observed_at": "2026-10-29T15:15:00+00:00",
        **over,
    }


def test_the_fixture_is_grain_syncs_shape():
    """sync/grain/tests/test_stream.py RECORD_KEYS: the two must move together."""
    assert set(rec()) == {
        "schema_version", "kind", "recording_id", "uid", "workspace", "title", "started_at",
        "ended_at", "duration_ms", "url", "owner", "recorders", "participants",
        "unresolved_participants", "participant_scope", "capture_source", "share_state",
        "sensitivity", "sensitivity_rules", "tags", "ical_uid", "scheduled_start", "scheduled_end",
        "summary",
        "action_items", "notes_version", "notes_first", "version", "observed_at",
    }


class TestMapping:
    def test_recorded(self):
        e = grain.to_event(rec(), "opsway")
        assert e["id"] == f"grain:{RID}:recorded"
        assert e["source"] == "grain" and e["type"] == "meeting.recorded"
        assert e["title"] == "Recorded: Quarterly planning review"
        assert e["t"] == "2026-10-29T14:45:00+00:00", "dated when the call ended"
        assert e["summary"].splitlines()[:5] == [
            "When: Thu 29 Oct 2026, 14:00–14:45 (UTC)",
            "Recorded by: Victor Lee <vlee@example.com>",
            "Participants: Victor Lee <vlee@example.com>; "
            "Jordan Doe <jdoe@example.com>; Kurt",
            "Invited, not seen: Kurt Gale <KurtG@acme.example>",
            "Recording: https://grain.com/share/recording/a1b2c3d4/AbCdEfGh",
        ]
        assert "Summary:\nThey agreed the backorder flow." in e["summary"]
        assert e["summary"].endswith(
            "Action items:\n- Send the estimate\n- Book UAT (Kurt <kurtg@acme.example>)"
        )

    def test_refs_link_the_recording_to_its_calendar_meeting(self):
        e = grain.to_event(rec(), "opsway")
        series = hashlib.sha256(b"abc123@google.com").hexdigest()[:24]
        assert e["refs"] == [
            {"uid": f"grain:opsway:meeting:{RID}", "label": "Quarterly planning review"},
            {"uid": f"gcal:opsway:event:{series}"},
        ]

    def test_the_recording_ref_is_the_graphs_uid(self):
        e = grain.to_event(rec(), "opsway")
        assert e["refs"][0]["uid"] == rec()["uid"]

    def test_the_calendar_ref_is_the_calendar_mappings(self):
        """The same hash readers/google names a meeting by, so both land on one ref in Mind."""
        from osnova_connector import gcal

        calendar = {"series_hash": hashlib.sha256(b"abc123@google.com").hexdigest()[:24]}
        assert grain.calendar_uid("opsway", "abc123@google.com") == gcal.event_uid(
            "opsway", calendar
        )

    def test_no_calendar_ref_without_an_ical_uid(self):
        for missing in (None, "", "  "):
            e = grain.to_event(rec(ical_uid=missing), "opsway")
            assert [r["uid"] for r in e["refs"]] == [f"grain:opsway:meeting:{RID}"]

    def test_people_and_uids(self):
        e = grain.to_event(rec(), "opsway")
        assert [(p["uid"], p["part"]) for p in e["people"]] == [
            ("email:opsway:vlee@example.com", "recorder"),
            ("email:opsway:jdoe@example.com", "attendee"),
            ("email:opsway:kurtg@acme.example", "invited"),
        ]
        for uid in [r["uid"] for r in e["refs"]] + [p["uid"] for p in e["people"]]:
            assert UID.match(uid), uid

    def test_notes(self):
        first = grain.to_event(rec(kind="notes", notes_first=True), "opsway")
        assert first["id"] == f"grain:{RID}:notes:0123456789abcdef"
        assert first["type"] == "meeting.notes"
        assert first["title"] == "Notes from Quarterly planning review"
        assert first["t"] == "2026-10-29T15:15:00+00:00", "dated when the notes were found"
        later = grain.to_event(rec(kind="notes", notes_version="fedcba9876543210"), "opsway")
        assert later["title"] == "Notes updated: Quarterly planning review"
        assert later["id"] != first["id"]
        assert grain.to_event(rec(kind="notes", notes_version=None), "opsway") is None

    def test_ids_are_stable(self):
        """The same change read twice is one id, which Mind skips the second time."""
        a = grain.to_event(rec(observed_at="2026-10-29T15:15:00Z"), "opsway")
        b = grain.to_event(rec(observed_at="2026-10-29T16:15:00Z", title="Renamed"), "opsway")
        assert a["id"] == b["id"]

    def test_no_transcript_ever(self):
        """The record carries none; were a field to appear, the event still would not."""
        leaked = rec(transcript=[{"text": "SPOKEN WORDS"}],
                     highlights=[{"text": "SPOKEN CLIP"}])
        e = grain.to_event(leaked, "opsway")
        assert "SPOKEN" not in json.dumps(e)
        assert set(e) == {"id", "t", "source", "type", "title", "summary", "people", "refs"}

    def test_a_sensitive_recording_goes_and_says_so(self):
        """Keep all recordings; Mind screens, weighing Grain's flag."""
        e = grain.to_event(
            rec(sensitivity="sensitive",
                sensitivity_rules=["Complaints & Misconduct", "Material Financials"]),
            "opsway",
        )
        assert e is not None and e["id"] == f"grain:{RID}:recorded"
        assert ("Grain flags this meeting as sensitive: Complaints & Misconduct, "
                "Material Financials") in e["summary"]
        bare = grain.to_event(rec(sensitivity="sensitive", sensitivity_rules=[]), "opsway")
        assert "Grain flags this meeting as sensitive\n" in bare["summary"] + "\n"
        for quiet in ("not_sensitive", "not_classified", None):
            assert "sensitive" not in grain.to_event(rec(sensitivity=quiet), "opsway")["summary"]

    def test_without_notes_yet(self):
        e = grain.to_event(rec(summary=None, action_items=[], notes_version=None), "opsway")
        assert "Summary:" not in e["summary"] and "Action items:" not in e["summary"]

    def test_untitled(self):
        e = grain.to_event(rec(title=""), "opsway")
        assert e["title"] == "Recorded: (untitled recording)"
        assert e["refs"][0] == {"uid": f"grain:opsway:meeting:{RID}"}

    def test_what_mind_does_not_get(self):
        for kind in ("baseline", "updated", "deleted", "weird"):
            assert grain.to_event(rec(kind=kind), "opsway") is None
        assert grain.to_event(rec(recording_id=""), "opsway") is None


class TestPush:
    @respx.mock
    async def test_a_recording_reaches_mind(self):
        e_id = f"grain:{RID}:recorded"
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(202, json={"accepted": [e_id]})
        )
        assert await handle("grain", push(rec(ended_at="2099-01-01T10:00:00Z")), S) == (
            204, "ingested"
        )
        sent = json.loads(route.calls[0].request.content)
        assert sent["events"][0]["id"] == e_id
        assert "backfill" not in sent, "a call that just ended is news"
        old = rec(started_at="2025-01-10T10:00:00Z", ended_at="2025-01-10T11:00:00Z")
        assert await handle("grain", push(old, gz=True), S) == (204, "ingested")
        assert json.loads(route.calls[1].request.content).get("backfill") is True, (
            "a call that ended long ago is history"
        )

    @respx.mock
    async def test_the_baseline_and_the_other_kinds_never_reach_mind(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        for kind in ("baseline", "updated", "deleted"):
            assert await handle("grain", push(rec(kind=kind)), S) == (204, "not for Mind")
        assert await handle("grain", push({"gmail_id": "x"}), S) == (
            204, "not a recording record"
        )
        assert route.call_count == 0

    @respx.mock
    async def test_a_sensitive_recording_reaches_mind(self):
        e_id = f"grain:{RID}:recorded"
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(202, json={"accepted": [e_id]})
        )
        flagged = rec(sensitivity="sensitive", sensitivity_rules=["Material Financials"])
        assert await handle("grain", push(flagged), S) == (204, "ingested")
        assert route.call_count == 1

    @respx.mock
    async def test_mind_down_means_try_again(self):
        respx.post(OBSERVE).mock(return_value=httpx.Response(503))
        status, _ = await handle("grain", push(rec(kind="notes")), S)
        assert status == 503


class TestActionItems:
    """A meeting's action items given to people: Mind's direct asks (OSNOVA mind-direct-asks)."""

    def notes(self, **over):
        return rec(kind="notes", **over)

    def test_an_item_with_an_address_is_its_own_event(self):
        [e] = grain.action_events(self.notes(), "opsway")
        key = hashlib.sha256(b"kurtg@acme.example\nBook UAT").hexdigest()[:16]
        assert e["id"] == f"grain:{RID}:action:{key}"
        assert e["type"] == "action.assigned" and e["source"] == "grain"
        assert e["title"] == "Action item for Kurt: Book UAT"
        assert e["people"] == [
            {
                "name": "Kurt",
                "email": "kurtg@acme.example",
                "part": "assignee",
                "uid": "email:opsway:kurtg@acme.example",
            }
        ]
        assert e["refs"] == grain.refs(self.notes(), "opsway")
        assert e["t"] == "2026-10-29T15:15:00+00:00"

    def test_its_summary_is_the_whole_meeting(self):
        [e] = grain.action_events(self.notes(), "opsway")
        assert e["summary"].startswith("From the meeting: Quarterly planning review\n")
        assert "They agreed the backorder flow." in e["summary"]
        # Every item of the meeting, not this one alone.
        assert (
            "- Send the estimate" in e["summary"]
            and "- Book UAT (Kurt <kurtg@acme.example>)" in e["summary"]
        )

    def test_a_name_only_assignee_is_the_meetings_person_of_that_name(self):
        items = [
            {"text": "Review the estimate", "assignee": {"name": "Jordan Doe"}},
            {"text": "Call the client", "assignee": {"name": "jordan  doe"}},
            {"text": "Ask Speaker 1", "assignee": {"name": "Speaker 1"}},
        ]
        es = grain.action_events(self.notes(action_items=items), "opsway")
        assert [(e["title"], e["people"][0]["uid"]) for e in es] == [
            (
                "Action item for Jordan Doe: Review the estimate",
                "email:opsway:jdoe@example.com",
            ),
            ("Action item for jordan  doe: Call the client", "email:opsway:jdoe@example.com"),
        ]

    def test_two_people_of_one_name_is_nobodys_ask(self):
        people = [
            {"name": "Anna Nowak", "email": "anna@example.com", "attended": True},
            {"name": "Anna Nowak", "email": "anna@client.pl", "attended": True},
        ]
        items = [{"text": "Send it", "assignee": {"name": "Anna Nowak"}}]
        assert (
            grain.action_events(self.notes(participants=people, action_items=items), "opsway") == []
        )

    def test_notes_updated_again_send_the_same_ids(self):
        first = grain.action_events(self.notes(), "opsway")
        again = grain.action_events(
            self.notes(notes_version="fedcba9876543210", summary="Updated."), "opsway"
        )
        assert [e["id"] for e in first] == [e["id"] for e in again]

    def test_none_without_an_assignee_or_from_a_recording(self):
        assert (
            grain.action_events(self.notes(action_items=[{"text": "Send the estimate"}]), "opsway")
            == []
        )
        assert grain.action_events(rec(), "opsway") == [], "a recording's own event brings none"
        assert grain.action_events(self.notes(notes_version=None), "opsway") == []

    def test_a_sensitive_meetings_item_says_so(self):
        flagged = self.notes(sensitivity="sensitive", sensitivity_rules=["Material Financials"])
        [e] = grain.action_events(flagged, "opsway")
        assert "Grain flags this meeting as sensitive: Material Financials" in e["summary"]

    @respx.mock
    async def test_notes_and_their_items_reach_mind(self):
        route = respx.post(OBSERVE).mock(
            side_effect=lambda request: httpx.Response(
                202, json={"accepted": [json.loads(request.content)["events"][0]["id"]]}
            )
        )
        assert await handle("grain", push(self.notes(observed_at="2099-01-01T10:00:00Z")), S) == (
            204,
            "ingested",
        )
        sent = [json.loads(c.request.content)["events"][0] for c in route.calls]
        assert [e["type"] for e in sent] == ["meeting.notes", "action.assigned"]
