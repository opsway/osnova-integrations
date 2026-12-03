"""Jira Cloud REST client. Read-only, paginated, retried.

Two endpoints and no more: issue search and project search. Everything this sync
knows comes from those, which keeps the surface small enough to reason about and
the permissions needed down to *browse*.

Authentication is HTTP Basic with the account email as the username and an API
token as the password. That is Atlassian's scheme for tokens, not a choice made
here — the token alone is not a credential, and sending it as a bearer fails
with a 401 that says nothing about why.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
import structlog
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

log = structlog.get_logger("jira_sync.jira")

# Jira caps page size at 100 for issue search regardless of what is asked for.
MAX_PAGE = 100


class JiraError(RuntimeError):
    """A call that cannot be retried into success."""


class Throttled(RuntimeError):
    """429 or 5xx — worth another attempt."""


class JiraClient:
    def __init__(self, url: str, user: str, api_key: str, timeout: float = 60.0) -> None:
        self._base = url.rstrip("/")
        # Built once. The header is the credential, so it is never logged and
        # never placed in a query string, where it would reach access logs.
        token = base64.b64encode(f"{user}:{api_key}".encode()).decode()
        self._client = httpx.AsyncClient(
            base_url=self._base,
            headers={"Authorization": f"Basic {token}", "Accept": "application/json"},
            timeout=timeout,
        )

    async def __aenter__(self) -> JiraClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    @retry(
        retry=retry_if_exception_type(Throttled),
        wait=wait_exponential(multiplier=2, min=2, max=60),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        r = await self._client.get(path, params=params)
        if r.status_code == 429 or r.status_code >= 500:
            # Jira sends Retry-After on 429. tenacity's backoff is the floor,
            # not a replacement: ignoring the header is how a sync earns a
            # longer ban than the one it was given.
            log.warning("throttled", status=r.status_code,
                        retry_after=r.headers.get("Retry-After"))
            raise Throttled(f"{r.status_code} on {path}")
        if r.status_code == 401:
            raise JiraError(
                "401 from Jira — the email/token pair was rejected. Jira Cloud wants "
                "the account email as the username and an API token as the password."
            )
        if r.status_code == 403:
            raise JiraError(f"403 on {path} — the account lacks permission for this call")
        if r.status_code >= 400:
            raise JiraError(f"{r.status_code} on {path}: {r.text[:200]}")
        return r.json()

    async def whoami(self) -> dict[str, Any]:
        """`/myself` — proves the credential before anything depends on it.

        Worth a call of its own: every other failure in this sync is ambiguous
        until it is known that the token works at all.
        """
        return await self._get("/rest/api/3/myself", {})

    async def projects(self, keys: list[str] | None = None,
                       batch_size: int = MAX_PAGE) -> list[dict[str, Any]]:
        """Every project the token can see, or only the named ones.

        Offset-paginated, unlike issue search — the two endpoints disagree and
        Jira has never reconciled them.
        """
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            params: dict[str, Any] = {
                "startAt": start,
                "maxResults": min(batch_size, MAX_PAGE),
                "expand": "lead",
            }
            if keys:
                params["keys"] = keys
            page = await self._get("/rest/api/3/project/search", params)
            values = page.get("values") or []
            out.extend(values)
            if page.get("isLast", True) or not values:
                break
            start += len(values)
        return out

    async def comments(self, issue_key: str, batch_size: int = MAX_PAGE) -> list[dict]:
        """Every comment on one issue.

        Only called when the inline `comment` field on a search result says it
        was truncated. Jira returns the first page of comments with the issue,
        which covers almost every issue and makes the common case free; this is
        the tail.
        """
        out: list[dict] = []
        start = 0
        while True:
            page = await self._get(
                f"/rest/api/3/issue/{issue_key}/comment",
                {"startAt": start, "maxResults": min(batch_size, MAX_PAGE)},
            )
            got = page.get("comments") or []
            out.extend(got)
            start += len(got)
            if not got or start >= int(page.get("total") or 0):
                break
        return out

    async def changelog(self, issue_key: str, total: int) -> list[dict]:
        """An issue's latest histories, at most one page, oldest first.

        Only called when the changelog a search embedded was cut short. Jira
        lists histories oldest first, so the latest are the last page: asked for
        directly, from `total`, rather than paging through the whole history.
        """
        page = await self._get(
            f"/rest/api/3/issue/{issue_key}/changelog",
            {"startAt": max(0, total - MAX_PAGE), "maxResults": MAX_PAGE},
        )
        return page.get("values") or []

    async def search(self, jql: str, fields: list[str],
                     batch_size: int = MAX_PAGE,
                     expand: str | None = None) -> list[dict[str, Any]]:
        """Issue search, token-paginated.

        `/rest/api/3/search/jql` rather than `/rest/api/3/search`: the offset
        endpoint is gone from Jira Cloud. The replacement returns a
        `nextPageToken` and no total, so a caller cannot know how far along it
        is — which is why the projection pass asks for one field and the fetch
        pass runs only over ids that already differ.
        """
        out: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "jql": jql,
                "fields": ",".join(fields),
                "maxResults": min(batch_size, MAX_PAGE),
            }
            if expand:
                params["expand"] = expand
            if token:
                params["nextPageToken"] = token
            page = await self._get("/rest/api/3/search/jql", params)
            issues = page.get("issues") or []
            out.extend(issues)
            token = page.get("nextPageToken")
            # `isLast` is absent on some responses; an empty token is the real
            # terminator and is checked first for that reason.
            if not token or page.get("isLast") or not issues:
                break
        return out
