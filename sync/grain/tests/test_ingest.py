"""The run: list Grain, then the stream decides ( — no graph any more).

A wrong `deleted` and a leaked transcript are the failures worth a test each;
everything else is recoverable by the next run.
"""

from __future__ import annotations

import pytest

from grain_sync import ingest
from grain_sync.config import Settings
from grain_sync.ingest import SourceCollapsed, run
from grain_sync.stream import MemoryState, Stream
from tests.test_mapping import RECORDING


class FakeClient:
    """Stands in for the Grain API."""

    def __init__(self, recordings: list[dict]) -> None:
        self._recordings = recordings
        self.transcript_calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def users(self):
        return [{"id": "u1", "name": "A", "email": "a@example.com"}]

    async def recordings(self, **kw):
        return self._recordings

    async def transcript(self, recording_id: str):
        self.transcript_calls.append(recording_id)
        return None


def settings(**kw) -> Settings:
    base = {"grain_token": "t", "grain_workspace": "opsway", "jira_site": "example",
            "not_people": "", "dry_run": True}
    return Settings(_env_file=None, **{**base, **kw})  # type: ignore[call-arg]


def sweep(**kw) -> Settings:
    """A full-listing run — the only kind that may decide a recording is gone."""
    return settings(lookback_days=0, **kw)


@pytest.fixture
def api(monkeypatch):
    def install(recordings: list[dict]) -> FakeClient:
        fake = FakeClient(recordings)
        monkeypatch.setattr(ingest, "GrainClient", lambda *a, **k: fake)
        return fake
    return install


def stream(docs: dict | None = None, seeded: bool = True):
    published: list[dict] = []
    state = MemoryState(docs, seeded=seeded)
    return Stream(state, published.append), state, published


def remembered(*ids: str) -> dict:
    return {i: {"version": "v", "notes_version": None, "deleted": False} for i in ids}


class TestGuardrail:
    async def test_a_collapsed_listing_halts_instead_of_announcing_deletions(self, api):
        # A workspace token downgraded to personal scope still answers 200 with a
        # handful of recordings, and every recording it can no longer see reads
        # as deleted. §5.7 guardrail 2, now counted against the stream's state.
        api([])
        st, state, published = stream(remembered(*[f"r{i}" for i in range(10)]))
        with pytest.raises(SourceCollapsed, match="access or token problem"):
            await run(sweep(), st, dry_run=False)
        assert published == [] and state.writes == 0

    async def test_one_deleted_recording_is_within_tolerance(self, api):
        listing = [dict(RECORDING, id=f"r{i}") for i in range(10)]
        api(listing)
        st, state, published = stream(remembered(*[f"r{i}" for i in range(10)], "gone"))
        counts = await run(sweep(max_gone_share=0.25), st, dry_run=False)
        assert counts["stream deleted"] == 1
        assert [r["recording_id"] for r in published if r["kind"] == "deleted"] == ["gone"]
        assert state.docs["gone"]["deleted"] is True

    async def test_a_windowed_run_never_announces_a_deletion(self, api):
        api([RECORDING])
        st, _, published = stream(remembered(*[f"r{i}" for i in range(10)]))
        counts = await run(settings(since="2026-08-01T00:00:00Z"), st, dry_run=False)
        assert "stream deleted" not in counts
        assert not [r for r in published if r["kind"] == "deleted"]


class TestCadence:
    async def test_the_window_is_computed_from_the_lookback(self):
        from datetime import UTC, datetime

        now = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        assert settings(lookback_days=7).window_start(now) == "2026-08-13T12:00:00Z"
        assert settings(lookback_days=0).window_start(now) == ""

    async def test_an_explicit_since_wins_over_the_lookback(self):
        assert settings(since="2020-01-01T00:00:00Z",
                        lookback_days=7).window_start() == "2020-01-01T00:00:00Z"


class TestScope:
    async def test_a_restricted_recording_never_leaves(self, api):
        api([dict(RECORDING, share_state="restricted")])
        st, _, published = stream()
        counts = await run(settings(), st, dry_run=False)
        assert counts["restricted skipped"] == 1
        assert published == []

    async def test_it_can_be_turned_off_deliberately(self, api):
        api([dict(RECORDING, share_state="restricted")])
        st, _, published = stream()
        counts = await run(settings(skip_restricted=False), st, dry_run=False)
        assert counts["stream recorded"] == 1 and len(published) == 1

    async def test_a_recording_with_no_id_is_skipped(self, api):
        api([{"title": "no id"}])
        st, _, published = stream()
        counts = await run(settings(), st, dry_run=False)
        assert counts["listed"] == 0 and published == []


class TestNoGraph:
    async def test_no_transcript_is_requested(self, api):
        fake = api([RECORDING])
        st, _, _ = stream()
        await run(settings(), st, dry_run=False)
        assert fake.transcript_calls == []

    async def test_unseeded_everything_listed_is_history(self, api):
        # With no graph to tell history from news, an unseeded stream baselines
        # what it lists and publishes nothing until the sweep seeds it.
        api([RECORDING])
        st, state, published = stream(seeded=False)
        counts = await run(settings(), st, dry_run=False)
        assert published == [] and counts["stream baseline"] == 1
        assert state.seeded() is False

    async def test_the_sweep_seeds_and_then_a_new_recording_is_news(self, api):
        api([RECORDING])
        st, state, published = stream(seeded=False)
        await run(sweep(), st, dry_run=False)
        assert state.seeded() is True and published == []
        api([RECORDING, dict(RECORDING, id="new-one")])
        await run(settings(), st, dry_run=False)
        assert [r["recording_id"] for r in published] == ["new-one"]

    def test_nothing_in_the_package_reaches_the_graph(self):
        import pathlib

        src = pathlib.Path(ingest.__file__).parent
        text = "\n".join(p.read_text() for p in src.glob("*.py"))
        for needle in ("MCP_URL", "Mycelium(", ".merge_nodes(", "doorbell.ring",
                       "osnova.example.com/mcp", "CHANGED_TOPIC"):
            assert needle not in text, needle


class TestDryRun:
    async def test_it_publishes_nothing_and_remembers_nothing(self, api):
        api([RECORDING])
        st, state, published = stream()
        counts = await run(settings(), st, dry_run=True)
        assert counts["stream recorded"] == 1
        assert published == [] and state.writes == 0


class TestDiagnose:
    """An instrument, not a sweep: it reads named recordings and writes nothing."""

    async def test_it_refuses_without_explicit_ids(self):
        from grain_sync.diagnose import run as diagnose

        assert await diagnose(settings(), []) == 2

    async def test_it_reports_ids_that_recur_across_recordings(self, monkeypatch, capsys):
        from grain_sync import diagnose as mod

        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *e): return None
            async def recording(self, rid):
                # The same participant id in both recordings — the shape that
                # would make the id a workspace-level key.
                return {"id": rid, "title": f"call {rid}", "participants": [
                    {"id": "stable-1", "name": "Evan Wu",
                     "email": "ewu@example.com", "scope": "internal",
                     "confirmed_attendee": True},
                    {"id": f"ephemeral-{rid}", "name": "Evan Wu",
                     "email": None, "scope": "unknown", "confirmed_attendee": True},
                ]}
        monkeypatch.setattr(mod, "GrainClient", lambda *a, **k: Client())
        assert await mod.run(settings(), ["r1", "r2"]) == 0
        out = capsys.readouterr().out
        assert "stable-1" in out and "MORE THAN ONE recording" in out
        assert "ephemeral-r1" in out

    async def test_it_says_so_when_every_id_is_per_recording(self, monkeypatch, capsys):
        from grain_sync import diagnose as mod

        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *e): return None
            async def recording(self, rid):
                return {"id": rid, "participants": [
                    {"id": f"only-{rid}", "name": "Someone", "email": None}]}
        monkeypatch.setattr(mod, "GrainClient", lambda *a, **k: Client())
        await mod.run(settings(), ["r1", "r2"])
        assert "scoped to its own recording" in capsys.readouterr().out


class TestDiagnoseHonesty:
    async def test_it_draws_no_conclusion_from_nothing(self, monkeypatch, capsys):
        # It once printed "no id appeared in more than one recording" after
        # reading zero recordings — a finding it had not earned.
        from grain_sync import diagnose as mod

        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *e): return None
            async def recording(self, rid): return None
        monkeypatch.setattr(mod, "GrainClient", lambda *a, **k: Client())
        assert await mod.run(settings(), ["bogus"]) == 1
        out = capsys.readouterr().out
        assert "no conclusion available" in out
        assert "every id is scoped" not in out

    async def test_one_recording_cannot_answer_stability(self, monkeypatch, capsys):
        from grain_sync import diagnose as mod

        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *e): return None
            async def recording(self, rid):
                return {"id": rid, "participants": [{"id": "p1", "name": "A"}]}
        monkeypatch.setattr(mod, "GrainClient", lambda *a, **k: Client())
        await mod.run(settings(), ["only-one"])
        assert "unanswerable from a single one" in capsys.readouterr().out
