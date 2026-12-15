"""The grain-ingested stream: the record, go-live without a flood, and idempotency."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from grain_sync import stream as st
from grain_sync.stream import MemoryState, Stream, build_record, plan
from tests.test_ingest import api, settings, sweep  # noqa: F401
from tests.test_mapping import RECORDING

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
RID = RECORDING["id"]
UID = f"grain:opsway:meeting:{RID}"

NOTES = {
    "ai_summary": {"text": "They agreed the backorder flow."},
    "ai_action_items": [
        {"status": "pending", "timestamp": 123, "text": "Send the estimate", "assignee": None},
        {"text": "Book UAT", "assignee": {"name": "Kurt", "email": "KurtG@acme.example"}},
    ],
}
# What must never reach the stream: the conversation and spans of it.
SPOKEN = {
    "transcript": [{"text": "SPOKEN WORDS"}],
    "highlights": [{"text": "SPOKEN HIGHLIGHT", "transcript": "SPOKEN CLIP"}],
}


def node(**over) -> dict:
    return {**RECORDING, **NOTES, **SPOKEN, **over}


class TestRecord:
    def test_the_fields(self):
        r = build_record(settings(), node(), "recorded", NOW)
        assert r["kind"] == "recorded" and r["schema_version"] == 1
        assert r["recording_id"] == RID and r["uid"] == UID
        assert r["title"] == "Quarterly planning review"
        assert r["started_at"] == "2026-08-20T16:32:48+00:00"
        assert r["ended_at"] == "2026-08-20T16:44:04+00:00"
        assert r["url"] == RECORDING["url"]
        assert r["owner"] == {"name": "Victor Lee", "email": "vlee@example.com"}
        assert r["ical_uid"] == "abc@google.com"
        assert r["summary"] == "They agreed the backorder flow."
        assert r["action_items"] == [
            {"text": "Send the estimate", "status": "pending"},
            {"text": "Book UAT",
             "assignee": {"name": "Kurt", "email": "kurtg@acme.example"}},
        ]
        assert r["notes_version"] and len(r["notes_version"]) == 16
        assert r["observed_at"] == NOW.isoformat()

    def test_participants_are_the_graphs(self):
        """Bots out, addresses kept; an addressless label is shown, never keyed."""
        r = build_record(settings(), node(), "recorded", NOW)
        assert {(p["email"], p["attended"]) for p in r["participants"]} == {
            ("vlee@example.com", True),
            ("jdoe@example.com", True),
            ("kurtg@acme.example", False),
        }
        assert r["unresolved_participants"] == ["Kurt"]

    def test_no_transcript_and_no_highlights(self):
        r = build_record(settings(), node(), "recorded", NOW)
        blob = json.dumps(r)
        assert "SPOKEN" not in blob
        assert "transcript" not in r and "highlights" not in r

    def test_notes_version_ignores_ticking_an_item_off(self):
        a = build_record(settings(), node(), "recorded", NOW)["notes_version"]
        done = [dict(NOTES["ai_action_items"][0], status="done"), NOTES["ai_action_items"][1]]
        b = build_record(settings(), node(ai_action_items=done), "recorded", NOW)
        assert b["notes_version"] == a
        c = build_record(settings(), node(ai_summary={"text": "Something else."}),
                         "recorded", NOW)
        assert c["notes_version"] != a

    def test_sensitivity_and_rule_names_but_nothing_else_of_the_match(self):
        from grain_sync.grain import narrow_sensitivity

        listed = narrow_sensitivity(node(
            sensitivity="sensitive", sensitivity_source="semantic",
            sensitivity_matches=[
                {"rule_name": "Material Financials", "rule_kind": "semantic",
                 "snippet": "SPOKEN SNIPPET", "matched_label": "SPOKEN LABEL"},
                {"rule_name": "Complaints & Misconduct", "rule_kind": "semantic"},
                {"rule_name": "Material Financials", "rule_kind": "semantic"},
            ]))
        r = build_record(settings(), listed, "recorded", NOW)
        assert r["sensitivity"] == "sensitive"
        assert r["sensitivity_rules"] == ["Complaints & Misconduct", "Material Financials"]
        assert "SPOKEN" not in json.dumps(r)

    def test_no_notes_yet(self):
        r = build_record(settings(), node(ai_summary=None, ai_action_items=[]), "recorded", NOW)
        assert r["summary"] is None and r["action_items"] == [] and r["notes_version"] is None

    def test_a_string_summary_is_tolerated(self):
        r = build_record(settings(), node(ai_summary="plain"), "recorded", NOW)
        assert r["summary"] == "plain"


def run_plan(nodes, state=None, seeded=True, held_uids=(), full=False, gone=()):
    return plan(settings(), nodes, state=state or {}, seeded=seeded,
                held_uids=set(held_uids), full_listing=full, gone_uids=gone, now=NOW)


class TestGoLive:
    def test_history_is_a_silent_baseline(self):
        p = run_plan([node()], seeded=False, held_uids={UID})
        assert p.records == []
        assert p.counts == {"baseline": 1}
        assert p.writes[RID]["baseline"] is True
        assert p.writes[RID]["notes_version"]
        # Digests only: nothing of the meeting is remembered.
        assert set(p.writes[RID]) == {"version", "notes_version", "baseline", "deleted",
                                      "seen_at"}

    def test_a_new_meeting_is_news_even_before_seeding(self):
        p = run_plan([node()], seeded=False, held_uids=set())
        assert [r["kind"] for r in p.records] == ["recorded"]

    def test_only_a_full_listing_seeds(self):
        assert run_plan([node()], seeded=False, held_uids={UID}, full=False).seed is False
        assert run_plan([node()], seeded=False, held_uids={UID}, full=True).seed is True
        assert run_plan([node()], seeded=True, full=True).seed is False

    def test_once_seeded_an_unknown_recording_is_new_whatever_the_graph_holds(self):
        # The graph was written and the stream's publish failed: the next run must still tell.
        p = run_plan([node()], seeded=True, held_uids={UID})
        assert [r["kind"] for r in p.records] == ["recorded"]

    def test_the_first_sweep_publishes_nothing_for_the_corpus(self):
        corpus = [node(id=f"r{i}") for i in range(50)]
        p = run_plan(corpus, seeded=False, held_uids={f"grain:opsway:meeting:r{i}"
                                                      for i in range(50)}, full=True)
        assert p.records == [] and len(p.writes) == 50 and p.seed


class TestChanges:
    def known(self, **over):
        r = build_record(settings(), node(**over), "recorded", NOW)
        return {RID: {"version": r["version"], "notes_version": r["notes_version"]}}

    def test_nothing_changed_nothing_published(self):
        p = run_plan([node()], state=self.known())
        assert p.records == [] and p.writes == {}

    def test_notes_that_arrive_later(self):
        state = self.known(ai_summary=None, ai_action_items=[])
        p = run_plan([node()], state=state)
        assert [(r["kind"], r["notes_first"]) for r in p.records] == [("notes", True)]
        assert p.writes[RID]["notes_version"] == p.records[0]["notes_version"]

    def test_notes_that_change(self):
        p = run_plan([node(ai_summary={"text": "Revised."})], state=self.known())
        assert [(r["kind"], r["notes_first"]) for r in p.records] == [("notes", False)]

    def test_a_retitle_is_updated(self):
        p = run_plan([node(title="Renamed")], state=self.known())
        assert [r["kind"] for r in p.records] == ["updated"]
        assert p.records[0]["title"] == "Renamed"

    def test_gone_from_a_full_listing_is_deleted_once(self):
        state = self.known()
        p = run_plan([], state=state, full=True, gone=[UID])
        assert p.records == [{"schema_version": 1, "kind": "deleted", "recording_id": RID,
                              "uid": UID, "workspace": "opsway",
                              "observed_at": NOW.isoformat()}]
        state[RID].update(p.writes[RID])
        assert run_plan([], state=state, full=True, gone=[UID]).records == []


class TestIdempotency:
    def test_a_second_run_publishes_nothing(self):
        state, sent = MemoryState(seeded=True), []
        s = Stream(state, sent.append)
        s.run(settings(), [node()], full_listing=False, now=NOW)
        s.run(settings(), [node()], full_listing=False, now=NOW)
        assert [r["kind"] for r in sent] == ["recorded"]

    def test_a_failed_publish_remembers_nothing_and_the_retry_sends_the_same(self):
        state = MemoryState(seeded=True)

        def broken(record):
            raise RuntimeError("pubsub down")

        with pytest.raises(RuntimeError):
            Stream(state, broken).run(settings(), [node()], full_listing=False, now=NOW)
        assert state.docs == {}
        sent: list[dict] = []
        Stream(state, sent.append).run(settings(), [node()], full_listing=False, now=NOW)
        assert [r["kind"] for r in sent] == ["recorded"]

    def test_seeding_is_remembered(self):
        state, sent = MemoryState(), []
        Stream(state, sent.append).run(settings(), [node()], full_listing=True, now=NOW)
        assert sent == [] and state.seeded()

    def test_a_dry_run_plans_and_touches_nothing(self):
        state, sent = MemoryState(seeded=True), []
        counts = Stream(state, sent.append).run(settings(), [node()], full_listing=False,
                                                now=NOW, dry_run=True)
        assert counts == {"stream recorded": 1}
        assert sent == [] and state.docs == {}


class TestInTheRun:
    async def test_the_run_feeds_the_stream_what_it_listed(self, api):  # noqa: F811
        api([node(id="r1"), node(id="r2", share_state="restricted")])
        state, sent = MemoryState(seeded=True), []
        counts = await run_ingest(settings(dry_run=False), Stream(state, sent.append))
        # The restricted recording never reaches the stream.
        assert [r["recording_id"] for r in sent] == ["r1"]
        assert counts["stream recorded"] == 1

    async def test_a_windowed_run_does_not_seed(self, api):  # noqa: F811
        api([node(id="r1")])
        state = MemoryState()
        await run_ingest(settings(dry_run=False), Stream(state, lambda r: None))
        assert not state.seeded() and state.docs["r1"]["baseline"] is True

    async def test_the_sweep_seeds(self, api):  # noqa: F811
        api([node(id="r1")])
        state = MemoryState()
        await run_ingest(sweep(dry_run=False), Stream(state, lambda r: None))
        assert state.seeded()

    async def test_skipping_restricted_a_newly_restricted_recording_is_deleted_by_the_sweep(
            self, api):  # noqa: F811
        # SKIP_RESTRICTED=true (the code's default): it leaves the listing, so it is gone.
        api([node(id="r1"), node(id="r2")])
        state, sent = MemoryState(seeded=True), []
        stream = Stream(state, sent.append)
        await run_ingest(sweep(dry_run=False, max_gone_share=0.9), stream)
        api([node(id="r1"), node(id="r2", share_state="restricted")])
        await run_ingest(sweep(dry_run=False, max_gone_share=0.9), stream)
        assert [(r["recording_id"], r["kind"]) for r in sent][-1] == ("r2", "deleted")


class TestRestrictedSent:
    """SKIP_RESTRICTED=false: every meeting goes to Mind, restricted ones included, and the
    day it is turned on, BASELINE_BEFORE holds the older restricted ones back as history."""

    CUT = "2026-12-15T00:00:00Z"
    OLD = "2026-12-14T23:59:00Z"
    NEW = "2026-12-15T10:00:00Z"

    def kept(self, **kw):
        return settings(skip_restricted=False, dry_run=False, **kw)

    async def test_a_restricted_recording_is_published_like_any_other(self, api):  # noqa: F811
        api([node(id="r1", share_state="restricted", start_datetime=self.NEW)])
        state, sent = MemoryState(seeded=True), []
        counts = await run_ingest(self.kept(baseline_before=self.CUT),
                                  Stream(state, sent.append))
        assert "restricted skipped" not in counts and counts["stream recorded"] == 1
        [rec] = sent
        assert (rec["recording_id"], rec["kind"], rec["share_state"]) == (
            "r1", "recorded", "restricted")
        # What Mind is told: the title, the people, Grain's notes — and still no transcript.
        assert rec["title"] == RECORDING["title"]
        assert {p.get("email") for p in rec["participants"]} >= {"vlee@example.com"}
        assert rec["summary"] and rec["action_items"]
        assert "SPOKEN" not in json.dumps(rec)

    async def test_the_baseline_holds_older_restricted_recordings_back(self, api):  # noqa: F811
        # The day it is turned on: a seeded stream that has skipped restricted recordings until
        # now. Its sweep lists them all for the first time; only those on or after the cutoff
        # are news, the rest is history, and nothing already remembered is touched.
        listing = [node(id="public"),
                   node(id="months-old", share_state="restricted"),
                   node(id="last-night", share_state="restricted", start_datetime=self.OLD),
                   node(id="today", share_state="restricted", start_datetime=self.NEW),
                   node(id="at-the-cut", share_state="restricted", start_datetime=self.CUT)]
        for run_settings in (sweep, settings):
            api(listing)
            before = build_record(settings(), node(id="public"), "recorded", NOW)
            state = MemoryState({"public": {"version": before["version"],
                                            "notes_version": before["notes_version"],
                                            "deleted": False}}, seeded=True)
            sent: list[dict] = []
            counts = await run_ingest(
                run_settings(skip_restricted=False, dry_run=False, baseline_before=self.CUT),
                Stream(state, sent.append))
            assert sorted((r["recording_id"], r["kind"]) for r in sent) == [
                ("at-the-cut", "recorded"), ("today", "recorded")]
            assert counts["stream baseline"] == 2 and "stream deleted" not in counts
            for rid in ("months-old", "last-night"):
                assert state.docs[rid]["baseline"] is True and state.docs[rid]["deleted"] is False

    async def test_without_the_baseline_the_sweep_would_announce_them_all(self, api):  # noqa: F811
        # Why BASELINE_BEFORE goes with the switch: the seeded sweep calls every one news.
        api([node(id="months-old", share_state="restricted"),
             node(id="today", share_state="restricted", start_datetime=self.NEW)])
        state, sent = MemoryState(seeded=True), []
        await run_ingest(sweep(skip_restricted=False, dry_run=False), Stream(state, sent.append))
        assert sorted(r["recording_id"] for r in sent) == ["months-old", "today"]

    async def test_a_newly_restricted_recording_is_updated_not_deleted(self, api):  # noqa: F811
        api([node(id="r1"), node(id="r2")])
        state, sent = MemoryState(seeded=True), []
        stream = Stream(state, sent.append)
        await run_ingest(sweep(skip_restricted=False, dry_run=False), stream)
        assert [r["kind"] for r in sent] == ["recorded", "recorded"]
        api([node(id="r1"), node(id="r2", share_state="restricted")])
        counts = await run_ingest(sweep(skip_restricted=False, dry_run=False), stream)
        assert "stream deleted" not in counts
        assert [(r["recording_id"], r["kind"], r["share_state"]) for r in sent[2:]] == [
            ("r2", "updated", "restricted")]
        assert state.docs["r2"]["deleted"] is False
        # And nothing more on the next sweep: the change is told once.
        await run_ingest(sweep(skip_restricted=False, dry_run=False), stream)
        assert len(sent) == 3


class TestBaselineBefore:
    """BASELINE_BEFORE: a never-seen recording that started before it is history."""

    CUT = "2026-11-01"  # RECORDING started 2026-08-20

    def plan(self, nodes, state=None, seeded=True, cut=CUT, **kw):
        return plan(settings(baseline_before=cut), nodes, state=state or {}, seeded=seeded,
                    held_uids=set(), full_listing=False, gone_uids=(), now=NOW, **kw)

    def test_an_unseen_recording_before_the_date_is_remembered_not_published(self):
        p = self.plan([node()])
        assert p.records == []
        assert p.counts == {"baseline": 1}
        # The go-live baseline's own shape: digests only, and the digests are current.
        rec = build_record(settings(), node(), "recorded", NOW)
        assert p.writes[RID] == {"version": rec["version"],
                                 "notes_version": rec["notes_version"],
                                 "baseline": True, "deleted": False,
                                 "seen_at": NOW.isoformat()}

    @pytest.mark.parametrize("start", ["2026-11-01T00:00:00Z", "2026-11-03T10:00:00Z"])
    def test_an_unseen_recording_on_or_after_the_date_is_recorded(self, start):
        p = self.plan([node(start_datetime=start)])
        assert [r["kind"] for r in p.records] == ["recorded"]
        assert p.writes[RID]["baseline"] is False

    def test_a_datetime_cutoff_with_an_offset(self):
        before = node(start_datetime="2026-11-01T09:00:00Z")
        assert self.plan([before], cut="2026-11-01T12:00:00+02:00").records == []
        assert self.plan([before], cut="2026-11-01T10:00:00+02:00").records != []

    def test_an_unseen_recording_with_no_start_is_recorded(self):
        p = self.plan([node(start_datetime=None)])
        assert [r["kind"] for r in p.records] == ["recorded"]

    def test_an_already_seen_recording_is_unchanged(self):
        known = TestChanges().known()
        assert self.plan([node()], state=known).records == []
        assert self.plan([node()], state=known).writes == {}
        p = self.plan([node(title="Renamed")], state=known)
        assert [r["kind"] for r in p.records] == ["updated"]

    def test_a_recording_announced_deleted_that_returns_is_recorded(self):
        # It has been seen: the option is about recordings the stream never saw.
        state = {RID: {**TestChanges().known()[RID], "deleted": True}}
        assert [r["kind"] for r in self.plan([node()], state=state).records] == ["recorded"]

    def test_unseeded_everything_listed_is_still_a_baseline(self):
        later = node(id="r-new", start_datetime="2026-11-03T10:00:00Z")
        p = plan(settings(baseline_before=self.CUT), [node(), later], state={}, seeded=False,
                 held_uids={UID, "grain:opsway:meeting:r-new"}, full_listing=True,
                 gone_uids=(), now=NOW)
        assert p.records == [] and p.counts == {"baseline": 2} and p.seed

    def test_later_changes_to_a_baselined_recording_publish_as_usual(self):
        state, sent = MemoryState(seeded=True), []
        s = Stream(state, sent.append)
        s.run(settings(baseline_before=self.CUT), [node(ai_summary=None, ai_action_items=[])],
              full_listing=False, now=NOW)
        assert sent == [] and state.docs[RID]["baseline"] is True
        # The option is a one-off: the next runs go without it.
        s.run(settings(), [node(ai_summary=None, ai_action_items=[], title="Renamed")],
              full_listing=False, now=NOW)
        assert [r["kind"] for r in sent] == ["updated"]
        s.run(settings(), [node(title="Renamed")], full_listing=False, now=NOW)
        assert [(r["kind"], r["notes_first"]) for r in sent[1:]] == [("notes", True)]
        s.run(settings(), [node(title="Renamed", ai_summary={"text": "Revised."})],
              full_listing=False, now=NOW)
        assert [(r["kind"], r["notes_first"]) for r in sent[2:]] == [("notes", False)]

    def test_a_dry_run_reports_what_it_would_baseline_and_publish(self):
        from structlog.testing import capture_logs

        state, sent = MemoryState(seeded=True), []
        nodes = [node(id="old-1"), node(id="old-2"),
                 node(id="new-1", start_datetime="2026-11-03T10:00:00Z")]
        with capture_logs() as logs:
            counts = Stream(state, sent.append).run(settings(baseline_before=self.CUT), nodes,
                                                    full_listing=True, now=NOW, dry_run=True)
        assert counts == {"stream baseline": 2, "stream recorded": 1}
        assert sent == [] and state.docs == {}
        line = next(e for e in logs if e["event"].startswith("stream (dry run)"))
        assert (line["would_baseline"], line["would_publish"]) == (2, 1)
        assert line["baseline_before"] == self.CUT

    def test_baselines_are_remembered_only_after_every_publish_is_confirmed(self):
        state = MemoryState(seeded=True)
        nodes = [node(id="old"), node(id="new", start_datetime="2026-11-03T10:00:00Z")]

        def broken(record):
            raise RuntimeError("pubsub down")

        with pytest.raises(RuntimeError):
            Stream(state, broken).run(settings(baseline_before=self.CUT), nodes,
                                      full_listing=False, now=NOW)
        assert state.docs == {}
        sent: list[dict] = []
        Stream(state, sent.append).run(settings(baseline_before=self.CUT), nodes,
                                       full_listing=False, now=NOW)
        assert [r["recording_id"] for r in sent] == ["new"]
        assert state.docs["old"]["baseline"] is True and state.docs["new"]["baseline"] is False

    async def test_it_applies_on_a_sweep_and_on_a_windowed_run(self, api):  # noqa: F811
        for run_settings in (sweep, settings):
            api([node(id="old"), node(id="new", start_datetime="2026-11-03T10:00:00Z")])
            state, sent = MemoryState(seeded=True), []
            counts = await run_ingest(run_settings(dry_run=False, baseline_before=self.CUT),
                                      Stream(state, sent.append))
            assert [(r["recording_id"], r["kind"]) for r in sent] == [("new", "recorded")]
            assert counts["stream baseline"] == 1 and state.docs["old"]["baseline"] is True

    def test_unset_is_todays_behaviour(self):
        nodes = [node(id="old"), node(id="new", start_datetime="2026-11-03T10:00:00Z")]
        p = self.plan(nodes, cut="")
        assert [(r["recording_id"], r["kind"]) for r in p.records] == [
            ("old", "recorded"), ("new", "recorded")]
        assert p.counts == {"recorded": 2}
        # A cutoff before every recording baselines nothing: the same plan as unset.
        assert self.plan(nodes, cut="2000-01-01") == p
        assert settings().baseline_before == "" and settings().baseline_cutoff is None


async def run_ingest(s, stream):
    from grain_sync.ingest import run

    return await run(s, stream, dry_run=s.dry_run)


# The record's fields are a contract with connectors/osnova (tests/test_grain.py builds the same
# shape). Adding one is additive; renaming or removing one is not.
RECORD_KEYS = {
    "schema_version", "kind", "recording_id", "uid", "workspace", "title", "started_at",
    "ended_at", "duration_ms", "url", "owner", "recorders", "participants",
    "unresolved_participants", "participant_scope", "capture_source", "share_state",
    "sensitivity", "sensitivity_rules", "tags", "ical_uid", "scheduled_start", "scheduled_end",
    "summary",
    "action_items", "notes_version", "notes_first", "version", "observed_at",
}


def test_the_record_shape_is_the_contract():
    assert set(build_record(settings(), node(), "recorded", NOW)) == RECORD_KEYS


def test_kinds_are_the_contract():
    assert st.KINDS == ("recorded", "notes", "updated", "deleted")
