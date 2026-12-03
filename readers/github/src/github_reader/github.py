"""GitHub's API, as the App.

Things a webhook payload doesn't say: who the members are (their verified-domain
addresses), how a workflow's earlier runs on a branch ended, which pull requests a
branch is the head of, and which commits a pull request brings. Everything is
read-only; the App holds no write permission.

The App authenticates with a short JWT signed by its private key, trades it for an
installation token on the organization, and keeps that token until shortly before
it expires.
"""

from __future__ import annotations

import time
from datetime import datetime

import httpx
import jwt
import structlog

log = structlog.get_logger(__name__)

# How many pull requests a branch lookup reads (newest first), and how many commits of a pull
# request are listed: the connector shows 30 at most.
PULLS_WINDOW = 10
COMMITS_WINDOW = 30

# How many earlier runs a CI lookup reads. A red stretch longer than this has an
# unknown start; the episode then says so rather than guessing (ci.py).
RUNS_WINDOW = 30

MEMBERS = """
query($org: String!, $after: String) {
  organization(login: $org) {
    membersWithRole(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { login name organizationVerifiedDomainEmails(login: $org) }
    }
  }
}
"""


class GitHubError(Exception):
    pass


class GitHubApp:
    def __init__(self, app_id: str, private_key: str, account: str, api_url: str,
                 http: httpx.AsyncClient) -> None:
        self._app_id = app_id
        self._key = private_key
        self._account = account
        self._api = api_url.rstrip("/")
        self._http = http
        self._token: str | None = None
        self._token_until = 0.0

    def _jwt(self) -> str:
        now = int(time.time())
        # Back-dated a minute for clock skew; GitHub refuses one over ten minutes.
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self._app_id},
                          self._key, algorithm="RS256")

    async def _installation_token(self) -> str:
        if self._token and time.time() < self._token_until:
            return self._token
        app_auth = {"Authorization": f"Bearer {self._jwt()}",
                    "Accept": "application/vnd.github+json"}
        r = await self._http.get(f"{self._api}/orgs/{self._account}/installation",
                                 headers=app_auth)
        if r.status_code != 200:
            raise GitHubError(f"no installation on {self._account}: {r.status_code}")
        r = await self._http.post(
            f"{self._api}/app/installations/{r.json()['id']}/access_tokens", headers=app_auth)
        if r.status_code != 201:
            raise GitHubError(f"installation token refused: {r.status_code}")
        body = r.json()
        expires = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
        self._token, self._token_until = body["token"], expires - 300
        return self._token

    async def _headers(self) -> dict:
        return {"Authorization": f"Bearer {await self._installation_token()}",
                "Accept": "application/vnd.github+json"}

    async def members(self) -> list[dict]:
        """Every member: login, name, and their addresses on the org's verified domains."""
        out: list[dict] = []
        after = None
        while True:
            r = await self._http.post(
                f"{self._api}/graphql", headers=await self._headers(),
                json={"query": MEMBERS, "variables": {"org": self._account, "after": after}})
            body = r.json() if r.status_code == 200 else {}
            if body.get("errors") or "data" not in body:
                raise GitHubError(f"members query failed: {r.status_code} {body.get('errors')}")
            page = body["data"]["organization"]["membersWithRole"]
            out.extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]:
                return out
            after = page["pageInfo"]["endCursor"]

    async def completed_runs(self, repo: str, workflow_id: int, branch: str) -> list[dict]:
        """The workflow's latest completed runs on a branch, newest first."""
        r = await self._http.get(
            f"{self._api}/repos/{repo}/actions/workflows/{workflow_id}/runs",
            headers=await self._headers(),
            params={"branch": branch, "status": "completed", "per_page": RUNS_WINDOW})
        if r.status_code != 200:
            raise GitHubError(f"runs of {repo} workflow {workflow_id}: {r.status_code}")
        return r.json().get("workflow_runs") or []

    async def attempt_conclusion(self, repo: str, run_id: int, attempt: int) -> str | None:
        """How one earlier attempt of a re-run ended."""
        r = await self._http.get(
            f"{self._api}/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}",
            headers=await self._headers())
        if r.status_code != 200:
            raise GitHubError(f"attempt {attempt} of {repo} run {run_id}: {r.status_code}")
        return r.json().get("conclusion")

    async def branch_pulls(self, repo: str, owner: str, branch: str) -> list[dict]:
        """The pull requests whose head is `owner:branch`, open or closed, newest first."""
        r = await self._http.get(
            f"{self._api}/repos/{repo}/pulls", headers=await self._headers(),
            params={"head": f"{owner}:{branch}", "state": "all", "sort": "created",
                    "direction": "desc", "per_page": PULLS_WINDOW})
        if r.status_code != 200:
            raise GitHubError(f"pulls of {repo} from {branch}: {r.status_code}")
        return r.json()

    async def pull_commits(self, repo: str, number: int) -> list[dict]:
        """A pull request's first commits, oldest first."""
        r = await self._http.get(
            f"{self._api}/repos/{repo}/pulls/{number}/commits", headers=await self._headers(),
            params={"per_page": COMMITS_WINDOW})
        if r.status_code != 200:
            raise GitHubError(f"commits of {repo}#{number}: {r.status_code}")
        return r.json()
