"""The App's API client against a mocked GitHub: the token dance, and member paging."""

from __future__ import annotations

import json

import httpx
import jwt
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from github_reader.github import GitHubApp

API = "https://api.github.test"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()).decode()


def page(nodes, more, cursor=None):
    return {"data": {"organization": {"membersWithRole": {
        "pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": nodes}}}}


@respx.mock
async def test_members_pages_through_with_one_installation_token():
    install = respx.get(f"{API}/orgs/opsway/installation").respond(200, json={"id": 42})
    token = respx.post(f"{API}/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_x", "expires_at": "2999-01-01T00:00:00Z"})
    graphql = respx.post(f"{API}/graphql").mock(side_effect=[
        httpx.Response(200, json=page([{"login": "a"}], True, "c1")),
        httpx.Response(200, json=page([{"login": "b"}], False)),
    ])
    async with httpx.AsyncClient() as http:
        gh = GitHubApp("123", PEM, "opsway", API, http)
        assert [m["login"] for m in await gh.members()] == ["a", "b"]

    assert install.call_count == 1 and token.call_count == 1
    app_jwt = install.calls[0].request.headers["authorization"].split(" ", 1)[1]
    claims = jwt.decode(app_jwt, KEY.public_key(), algorithms=["RS256"])
    assert claims["iss"] == "123" and claims["exp"] - claims["iat"] <= 600
    assert graphql.calls[1].request.headers["authorization"] == "Bearer ghs_x"
    assert json.loads(graphql.calls[1].request.content)["variables"] == {
        "org": "opsway", "after": "c1"}


@respx.mock
async def test_completed_runs_asks_for_the_branch():
    respx.get(f"{API}/orgs/opsway/installation").respond(200, json={"id": 42})
    respx.post(f"{API}/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_x", "expires_at": "2999-01-01T00:00:00Z"})
    runs = respx.get(f"{API}/repos/opsway/r/actions/workflows/7/runs").respond(
        200, json={"workflow_runs": [{"id": 1}]})
    async with httpx.AsyncClient() as http:
        assert await GitHubApp("1", PEM, "opsway", API, http).completed_runs(
            "opsway/r", 7, "main") == [{"id": 1}]
    params = runs.calls[0].request.url.params
    assert params["branch"] == "main" and params["status"] == "completed"


@respx.mock
async def test_branch_pulls_asks_for_the_head_newest_first():
    respx.get(f"{API}/orgs/opsway/installation").respond(200, json={"id": 42})
    respx.post(f"{API}/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_x", "expires_at": "2999-01-01T00:00:00Z"})
    pulls = respx.get(f"{API}/repos/opsway/r/pulls").respond(200, json=[{"number": 5}])
    commits = respx.get(f"{API}/repos/opsway/r/pulls/5/commits").respond(200, json=[{"sha": "a"}])
    async with httpx.AsyncClient() as http:
        gh = GitHubApp("1", PEM, "opsway", API, http)
        assert await gh.branch_pulls("opsway/r", "opsway", "feat/x") == [{"number": 5}]
        assert await gh.pull_commits("opsway/r", 5) == [{"sha": "a"}]
    params = pulls.calls[0].request.url.params
    assert params["head"] == "opsway:feat/x" and params["state"] == "all"
    assert params["sort"] == "created" and params["direction"] == "desc"
    assert commits.calls[0].request.url.params["per_page"] == "30"
