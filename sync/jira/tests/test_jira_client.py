"""The HTTP client. Pagination and refusals, against a mocked Jira."""

from __future__ import annotations

import base64

import httpx
import pytest
import respx
from tenacity import wait_none

from jira_sync.jira import JiraClient, JiraError, Throttled

BASE = "https://example.atlassian.net"


def client() -> JiraClient:
    return JiraClient(BASE, "a@b.c", "token")


class TestAuth:
    @respx.mock
    async def test_basic_auth_carries_email_and_token(self):
        # Jira Cloud rejects the token as a bearer with a 401 that explains
        # nothing, so the scheme is worth asserting rather than assuming.
        route = respx.get(f"{BASE}/rest/api/3/myself").mock(
            return_value=httpx.Response(200, json={"displayName": "A"}))
        async with client() as c:
            await c.whoami()
        sent = route.calls[0].request.headers["authorization"]
        assert sent == "Basic " + base64.b64encode(b"a@b.c:token").decode()

    @respx.mock
    async def test_401_says_what_is_actually_wrong(self):
        respx.get(f"{BASE}/rest/api/3/myself").mock(return_value=httpx.Response(401))
        async with client() as c:
            with pytest.raises(JiraError, match="email"):
                await c.whoami()

    @respx.mock
    async def test_403_names_permission_not_credentials(self):
        respx.get(f"{BASE}/rest/api/3/project/search").mock(return_value=httpx.Response(403))
        async with client() as c:
            with pytest.raises(JiraError, match="permission"):
                await c.projects()

    @respx.mock
    async def test_the_token_is_never_in_the_query_string(self):
        route = respx.get(f"{BASE}/rest/api/3/myself").mock(
            return_value=httpx.Response(200, json={}))
        async with client() as c:
            await c.whoami()
        assert "token" not in str(route.calls[0].request.url)


class TestIssuePaging:
    @respx.mock
    async def test_follows_the_next_page_token(self):
        respx.get(url__startswith=f"{BASE}/rest/api/3/search/jql").mock(
            side_effect=[
                httpx.Response(200, json={"issues": [{"key": "A-1"}], "nextPageToken": "t2"}),
                httpx.Response(200, json={"issues": [{"key": "A-2"}], "nextPageToken": None}),
            ])
        async with client() as c:
            rows = await c.search("ORDER BY key ASC", ["updated"])
        assert [r["key"] for r in rows] == ["A-1", "A-2"]

    @respx.mock
    async def test_stops_on_is_last_even_with_a_token(self):
        respx.get(url__startswith=f"{BASE}/rest/api/3/search/jql").mock(
            side_effect=[
                httpx.Response(200, json={"issues": [{"key": "A-1"}],
                                          "nextPageToken": "t2", "isLast": True}),
                httpx.Response(500),
            ])
        async with client() as c:
            assert len(await c.search("x", ["updated"])) == 1

    @respx.mock
    async def test_an_empty_result_terminates(self):
        respx.get(url__startswith=f"{BASE}/rest/api/3/search/jql").mock(
            return_value=httpx.Response(200, json={"issues": []}))
        async with client() as c:
            assert await c.search("x", ["updated"]) == []

    @respx.mock
    async def test_page_size_is_capped_at_jiras_own_limit(self):
        route = respx.get(url__startswith=f"{BASE}/rest/api/3/search/jql").mock(
            return_value=httpx.Response(200, json={"issues": []}))
        async with client() as c:
            await c.search("x", ["updated"], batch_size=5000)
        assert route.calls[0].request.url.params["maxResults"] == "100"


class TestProjectPaging:
    @respx.mock
    async def test_offset_paginates_until_is_last(self):
        # Project search is offset-based while issue search is token-based.
        # Jira has never reconciled the two, so both paths need covering.
        respx.get(url__startswith=f"{BASE}/rest/api/3/project/search").mock(
            side_effect=[
                httpx.Response(200, json={"values": [{"key": "A"}], "isLast": False}),
                httpx.Response(200, json={"values": [{"key": "B"}], "isLast": True}),
            ])
        async with client() as c:
            assert [p["key"] for p in await c.projects()] == ["A", "B"]

    @respx.mock
    async def test_no_values_terminates_even_without_is_last(self):
        respx.get(url__startswith=f"{BASE}/rest/api/3/project/search").mock(
            return_value=httpx.Response(200, json={"values": []}))
        async with client() as c:
            assert await c.projects() == []


class TestRetries:
    @respx.mock
    async def test_429_is_retried_and_then_succeeds(self):
        respx.get(f"{BASE}/rest/api/3/myself").mock(side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"displayName": "A"}),
        ])
        async with client() as c:
            c._get.retry.wait = wait_none()
            assert (await c.whoami())["displayName"] == "A"

    @respx.mock
    async def test_a_persistent_5xx_eventually_raises(self):
        respx.get(f"{BASE}/rest/api/3/myself").mock(return_value=httpx.Response(503))
        async with client() as c:
            # The real backoff is 2s..60s across five attempts. Waiting it out
            # would add thirty seconds to every run of this suite to observe a
            # behaviour that is tenacity's, not ours.
            c._get.retry.wait = wait_none()
            with pytest.raises(Throttled):
                await c.whoami()
