"""The HTTP client. Pagination, refusals, and what it refuses to ask for."""

from __future__ import annotations

import httpx
import pytest
import respx
from tenacity import wait_none

from grain_sync.grain import GrainClient, GrainError, Throttled

BASE = "https://api.grain.com"
LIST = f"{BASE}/_/public-api/v2/recordings"


def client() -> GrainClient:
    # `pace=0`: the real client spaces requests to stay under Grain's 300/minute
    # workspace budget, and waiting that out here would add seconds per test to
    # observe a sleep. `TestPacing` covers the pacing itself.
    return GrainClient("tok", base_url=BASE, api_version="2026-10-01", pace=0)


class TestAuth:
    @respx.mock
    async def test_the_token_is_a_bearer_and_the_version_is_pinned(self):
        route = respx.post(f"{BASE}/_/public-api/v2/users").mock(
            return_value=httpx.Response(200, json={"users": [{"id": "u1"}]}))
        async with client() as c:
            assert len(await c.users()) == 1
        sent = route.calls[0].request.headers
        assert sent["authorization"] == "Bearer tok"
        assert sent["public-api-version"] == "2026-10-01"

    @respx.mock
    async def test_the_token_is_never_in_the_query_string(self):
        route = respx.post(f"{BASE}/_/public-api/v2/users").mock(
            return_value=httpx.Response(200, json={"users": []}))
        async with client() as c:
            await c.users()
        assert "tok" not in str(route.calls[0].request.url)

    @respx.mock
    async def test_401_names_the_kind_of_token_needed(self):
        respx.post(f"{BASE}/_/public-api/v2/users").mock(return_value=httpx.Response(401))
        async with client() as c:
            with pytest.raises(GrainError, match="Workspace"):
                await c.users()

    @respx.mock
    async def test_403_separates_permission_from_credentials(self):
        respx.post(LIST).mock(return_value=httpx.Response(403))
        async with client() as c:
            with pytest.raises(GrainError, match="personal token"):
                await c.recordings()


class TestListing:
    @respx.mock
    async def test_it_follows_the_cursor_to_the_end(self):
        respx.post(LIST).mock(side_effect=[
            httpx.Response(200, json={"recordings": [{"id": "a"}], "cursor": "c1"}),
            httpx.Response(200, json={"recordings": [{"id": "b"}], "cursor": None}),
        ])
        async with client() as c:
            got = await c.recordings()
        assert [r["id"] for r in got] == ["a", "b"]

    @respx.mock
    async def test_the_cursor_is_sent_back_with_the_same_body(self):
        respx.post(LIST).mock(side_effect=[
            httpx.Response(200, json={"recordings": [{"id": "a"}], "cursor": "c1"}),
            httpx.Response(200, json={"recordings": [], "cursor": None}),
        ])
        async with client() as c:
            await c.recordings()
        import json

        second = json.loads(respx.calls[1].request.content)
        assert second["cursor"] == "c1"
        assert second["include"]["participants"] is True

    @respx.mock
    async def test_the_body_carries_nothing_the_schema_rejects(self):
        # The request schema is closed, and a stray key is a 400 for the whole
        # listing, not a warning:
        #   Schema does not allow additional properties. At path: #/limit.
        # `limit` belongs to Grain's MCP tooling and not to this endpoint, and it
        # cost a deploy to find out.
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"recordings": [], "cursor": None}))
        async with client() as c:
            await c.recordings(since="2026-01-01T00:00:00Z")
        import json

        assert set(json.loads(respx.calls[0].request.content)) == {"include", "filter"}

    @respx.mock
    async def test_it_accepts_the_shape_the_deployed_api_answers_with(self):
        # Documented as `recordings`; the live API answered `list`. Reading only
        # one of them would return zero recordings, cleanly, forever.
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"list": [{"id": "a"}], "cursor": None}))
        async with client() as c:
            assert len(await c.recordings()) == 1

    @respx.mock
    async def test_a_cursor_that_never_empties_raises_rather_than_loops(self):
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"recordings": [{"id": "a"}],
                                                   "cursor": "always"}))
        async with client() as c:
            with pytest.raises(GrainError, match="did not terminate"):
                await c.recordings(max_pages=3)

    @respx.mock
    async def test_since_is_sent_as_a_lower_bound(self):
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"recordings": [], "cursor": None}))
        async with client() as c:
            await c.recordings(since="2026-01-01T00:00:00Z")
        import json

        body = json.loads(respx.calls[0].request.content)
        assert body["filter"] == {"after_datetime": "2026-01-01T00:00:00Z"}


class TestWhatItNeverAsksFor:
    @respx.mock
    async def test_listing_a_thousand_recordings_fetches_no_transcript(self):
        # as it now stands. The transcript IS fetched — but per *changed*
        # meeting, from `ingest`, and never from the listing. That distinction is
        # the whole cost control: a transcript per listing row is thousands of requests
        # against a 300-per-minute budget shared with the whole workspace, which
        # is the 429 storm this assertion exists to keep out.
        transcript = respx.get(url__regex=r".*/transcript.*")
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"recordings": [{"id": "a"}],
                                                   "cursor": None}))
        async with client() as c:
            await c.recordings()
        assert not transcript.called

    @respx.mock
    async def test_private_notes_are_still_never_asked_for(self):
        # `ai_summary`, `ai_action_items` and `highlights` used to be asserted
        # absent here too. an earlier decision's reversal is what changed that, and the guard
        # did not disappear — it moved to where it now belongs. This file can
        # only say what was *requested*; what matters after the reversal is what
        # reaches the graph, and `test_mapping.py` asserts that no generated
        # content lands on the mirrored record.
        #
        # These three stay out regardless. `private_notes` is somebody's own
        # notes and Personal-API-only besides, so a workspace token would earn a
        # 400 for something nobody wants; the other two name systems this graph
        # does not model.
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"recordings": [], "cursor": None}))
        async with client() as c:
            await c.recordings()
        import json

        include = json.loads(respx.calls[0].request.content)["include"]
        for never in ("private_notes", "hubspot", "screenshares"):
            assert never not in include


class TestTranscript:
    @respx.mock
    async def test_the_segments_come_back_from_a_bare_array(self):
        # Grain's documented shape: the response IS the array, not an object
        # wrapping one.
        respx.get(f"{BASE}/_/public-api/v2/recordings/r1/transcript").mock(
            return_value=httpx.Response(200, json=[
                {"start": 8000, "end": 9000, "text": "Hello there.",
                 "speaker": "Obi Wan", "participant_id": "p1"},
            ]))
        async with client() as c:
            got = await c.transcript("r1")
        assert got is not None and got[0]["text"] == "Hello there."

    @respx.mock
    async def test_a_wrapped_array_is_read_too(self):
        # Same reason `recordings()` accepts `recordings` and `list`: this API has
        # already answered in an undocumented shape once, and reading only the
        # documented one is how a field is lost silently.
        respx.get(f"{BASE}/_/public-api/v2/recordings/r1/transcript").mock(
            return_value=httpx.Response(200, json={"transcript": [{"text": "hi"}]}))
        async with client() as c:
            assert await c.transcript("r1") == [{"text": "hi"}]

    @respx.mock
    async def test_a_recording_with_no_transcript_is_none_rather_than_an_error(self):
        # Grain answers 404 here for a recording it is still processing, while
        # that same recording appears perfectly in the listing. The meeting must
        # still reach the graph.
        respx.get(f"{BASE}/_/public-api/v2/recordings/r1/transcript").mock(
            return_value=httpx.Response(404, json={"error": "not found"}))
        async with client() as c:
            assert await c.transcript("r1") is None

    @respx.mock
    async def test_a_rejected_credential_still_raises(self):
        # A 401 is wrong for every call rather than for this one, so swallowing it
        # would turn a dead token into a corpus with no transcripts and no
        # complaint anywhere.
        respx.get(f"{BASE}/_/public-api/v2/recordings/r1/transcript").mock(
            return_value=httpx.Response(401, json={"error": "nope"}))
        async with client() as c:
            with pytest.raises(GrainError, match="401"):
                await c.transcript("r1")

    @respx.mock
    async def test_an_empty_transcript_is_none_not_an_empty_list(self):
        # "Nobody spoke" and "nothing was fetched" must not be the same value to
        # whoever drains the lane.
        respx.get(f"{BASE}/_/public-api/v2/recordings/r1/transcript").mock(
            return_value=httpx.Response(200, json=[]))
        async with client() as c:
            assert await c.transcript("r1") is None


class TestPacing:
    @respx.mock
    async def test_requests_are_spaced_rather_than_sent_as_fast_as_possible(self):
        # The 300/minute ceiling is the *workspace's*, shared with anything else
        # holding a token. The first live sweep sent its requests flat out and
        # earned a run of 429s; pacing is what makes a sweep polite instead of
        # merely recoverable.
        from time import monotonic

        respx.post(LIST).mock(side_effect=[
            httpx.Response(200, json={"recordings": [{"id": "a"}], "cursor": "c"}),
            httpx.Response(200, json={"recordings": [], "cursor": None}),
        ])
        c = GrainClient("tok", base_url=BASE, pace=0.15)
        started = monotonic()
        async with c:
            await c.recordings()
        assert monotonic() - started >= 0.15


class TestThrottling:
    @respx.mock
    async def test_a_429_is_retried_and_then_succeeds(self):
        respx.post(LIST).mock(side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"recordings": [{"id": "a"}], "cursor": None}),
        ])
        async with client() as c:
            c._call.retry.wait = wait_none()
            assert len(await c.recordings()) == 1

    @respx.mock
    async def test_a_persistent_5xx_eventually_raises(self):
        respx.post(LIST).mock(return_value=httpx.Response(503))
        async with client() as c:
            # The real backoff is 2s..60s across five attempts. Waiting it out
            # would add thirty seconds to every run of this suite to observe a
            # behaviour that is tenacity's, not ours.
            c._call.retry.wait = wait_none()
            with pytest.raises(Throttled):
                await c.recordings()

    @respx.mock
    async def test_an_empty_body_is_a_failure_not_an_empty_listing(self):
        respx.post(LIST).mock(return_value=httpx.Response(200, content=b""))
        async with client() as c:
            with pytest.raises(GrainError, match="empty body"):
                await c.recordings()


class TestBudgetHeaders:
    """A fixed pace was wrong; the server says what is left, so listen to it."""

    @respx.mock
    async def test_an_exhausted_budget_holds_before_the_next_request(self):
        # Measured on a real sweep: a fixed 240/minute still earned a 429 on
        # nearly every page, with `x-ratelimit-remaining: 0` and `Retry-After: 1`.
        # Reacting to the header spends a wait instead of a refusal.
        from time import monotonic

        respx.post(LIST).mock(side_effect=[
            httpx.Response(200, headers={"x-ratelimit-remaining": "0", "Retry-After": "1"},
                           json={"recordings": [{"id": "a"}], "cursor": "c"}),
            httpx.Response(200, headers={"x-ratelimit-remaining": "290"},
                           json={"recordings": [], "cursor": None}),
        ])
        c = GrainClient("tok", base_url=BASE, pace=0)
        started = monotonic()
        async with c:
            await c.recordings()
        assert monotonic() - started >= 1.0

    @respx.mock
    async def test_a_healthy_budget_is_not_waited_on(self):
        from time import monotonic

        respx.post(LIST).mock(side_effect=[
            httpx.Response(200, headers={"x-ratelimit-remaining": "290"},
                           json={"recordings": [{"id": "a"}], "cursor": "c"}),
            httpx.Response(200, headers={"x-ratelimit-remaining": "289"},
                           json={"recordings": [], "cursor": None}),
        ])
        c = GrainClient("tok", base_url=BASE, pace=0)
        started = monotonic()
        async with c:
            await c.recordings()
        assert monotonic() - started < 0.5

    @respx.mock
    async def test_a_missing_header_falls_back_to_the_floor(self):
        respx.post(LIST).mock(
            return_value=httpx.Response(200, json={"recordings": [], "cursor": None}))
        c = GrainClient("tok", base_url=BASE, pace=0)
        async with c:
            assert await c.recordings() == []


MATCH = {"id": "m1", "rule_name": "Material Financials", "rule_kind": "semantic",
         "snippet": "SPOKEN SNIPPET", "matched_label": "SOME LABEL", "start_ms": 1,
         "end_ms": 2, "score": 0.9, "match_reason": "SPOKEN REASON"}


class TestApi20261001:
    """API 2026-10-01: additive for what this sync reads; the new
    `sensitivity_matches` include is cut to rule names at the client."""

    @respx.mock
    async def test_the_listing_asks_for_sensitivity_matches_and_keeps_only_rule_names(self):
        import json

        respx.post(LIST).mock(return_value=httpx.Response(200, json={
            "recordings": [{"id": "a", "sensitivity": "sensitive",
                            "sensitivity_source": "semantic",
                            "sensitivity_matches": [MATCH, "junk"]}],
            "cursor": None}))
        async with client() as c:
            [node] = await c.recordings()
        assert json.loads(respx.calls[0].request.content)["include"]["sensitivity_matches"]
        assert node["sensitivity_matches"] == [
            {"rule_name": "Material Financials", "rule_kind": "semantic"}]
        assert "SPOKEN" not in json.dumps(node) and "LABEL" not in json.dumps(node)
        assert node["sensitivity"] == "sensitive"

    @respx.mock
    async def test_one_recording_is_narrowed_too(self):
        import json

        respx.post(f"{BASE}/_/public-api/v2/recordings/a").mock(return_value=httpx.Response(
            200, json={"id": "a", "sensitivity_matches": [MATCH]}))
        async with client() as c:
            node = await c.recording("a")
        assert "SPOKEN" not in json.dumps(node)

    @respx.mock
    async def test_a_recording_without_matches_is_untouched(self):
        respx.post(LIST).mock(return_value=httpx.Response(200, json={
            "recordings": [{"id": "a", "sensitivity": "not_classified",
                            "sensitivity_source": None}], "cursor": None}))
        async with client() as c:
            [node] = await c.recordings()
        assert node == {"id": "a", "sensitivity": "not_classified",
                        "sensitivity_source": None}
