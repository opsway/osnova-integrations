"""Async Google Calendar REST client.

Reads one thing: the **primary calendar** of an in-scope mailbox, through the
same keyless impersonation as Gmail (`auth.Impersonator`, signJwt as
mail-reader@, sub = the mailbox). The scope is `calendar.readonly`; nothing
here creates, edits or answers an event.

Two reads, for two jobs:

  list_changes()        the sync. `singleEvents=false`, so a recurring meeting
                        arrives as ONE series (with its RRULE) and only the
                        occurrences somebody changed arrive on their own, as
                        exceptions carrying `recurringEventId` and
                        `originalStartTime`. That is what keeps a daily
                        stand-up from flooding: the series is one record, and
                        an occurrence is a record only when it really changed.
                        A full sync starts at "now" (`timeMin`): nothing that
                        has already ended is read. An incremental sync passes
                        only the `syncToken`, which Google requires.

  upcoming_instances()  the "starting soon" window. `singleEvents=true` over
                        the next ~35 minutes, so a series is expanded into the
                        one occurrence that is about to start, and nothing else.
                        Bounded on both sides on purpose — without `timeMax` an
                        expanded series runs forever (measured: 2,500 events
                        per mailbox).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime

import httpx
import structlog
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from .auth import Impersonator
from .config import CALENDAR_SCOPE, Settings

log = structlog.get_logger(__name__)

CALENDAR_API = "https://www.googleapis.com/calendar/v3"
# The impersonated user's own calendar. Other calendars they can see (shared,
# subscribed, resources) are never listed.
PRIMARY = "primary"
PAGE_SIZE = 250
# A runaway listing stops here rather than walking a calendar for an hour.
MAX_PAGES = 40


class CalendarError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"calendar api error [{status}]: {body[:400]}")
        self.status = status
        self.body = body


class SyncTokenExpired(CalendarError):
    """410 Gone: the syncToken is no longer valid. Recovered by a full sync."""


class CalendarUnavailable(CalendarError):
    """The calendar cannot be read: no calendar, suspended user, or a Group."""


class CalendarRateLimited(CalendarError):
    """403 rateLimitExceeded / 429. Retryable."""


class CalendarTransient(CalendarError):
    """5xx, or a 401 after which the token is re-minted. Retryable."""


@dataclass
class ChangeSet:
    items: list[dict] = field(default_factory=list)
    # None when Google returned no token (or the listing was cut short): the
    # next run does a full sync again, which is safe because changes are
    # detected against stored snapshots, not against the listing.
    next_sync_token: str | None = None


def _rfc3339(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class CalendarClient:
    def __init__(
        self, impersonator: Impersonator, client: httpx.AsyncClient, settings: Settings
    ) -> None:
        self._imp = impersonator
        self._http = client
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._per_user = settings.per_user_concurrency

    def _sem(self, user: str) -> asyncio.Semaphore:
        if user not in self._sems:
            self._sems[user] = asyncio.Semaphore(self._per_user)
        return self._sems[user]

    @retry(
        retry=retry_if_exception_type(
            (CalendarRateLimited, CalendarTransient, httpx.TransportError)
        ),
        wait=wait_exponential_jitter(initial=1, max=30),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    async def _get(self, user: str, params: list[tuple[str, str]]) -> dict:
        token = await self._imp.token_for(user, [CALENDAR_SCOPE])
        async with self._sem(user):
            resp = await self._http.get(
                f"{CALENDAR_API}/calendars/{PRIMARY}/events",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
        if resp.status_code < 400:
            return resp.json()
        body = resp.text
        if resp.status_code == 410:
            raise SyncTokenExpired(resp.status_code, body)
        if resp.status_code == 401:
            self._imp.forget(user, [CALENDAR_SCOPE])
            raise CalendarTransient(resp.status_code, body)
        if resp.status_code == 429 or (
            resp.status_code == 403 and "rateLimitExceeded" in body
        ):
            raise CalendarRateLimited(resp.status_code, body)
        if resp.status_code == 404 or (
            resp.status_code in (400, 403) and "not authorized" in body.lower()
        ):
            raise CalendarUnavailable(resp.status_code, body)
        if resp.status_code >= 500:
            raise CalendarTransient(resp.status_code, body)
        raise CalendarError(resp.status_code, body)

    async def list_changes(
        self, user: str, *, sync_token: str | None = None, time_min: datetime | None = None
    ) -> ChangeSet:
        """Every changed event since `sync_token`, or a full listing from `time_min`.

        `showDeleted=true` on the full listing too, so a full re-sync after a
        410 sees cancellations it would otherwise miss. Raises SyncTokenExpired
        on 410; the caller falls back to a full sync.
        """
        base: list[tuple[str, str]] = [
            ("singleEvents", "false"),
            ("showDeleted", "true"),
            ("maxResults", str(PAGE_SIZE)),
        ]
        if sync_token:
            base.append(("syncToken", sync_token))
        elif time_min is not None:
            base.append(("timeMin", _rfc3339(time_min)))

        out = ChangeSet()
        page_token: str | None = None
        for _ in range(MAX_PAGES):
            params = list(base)
            if page_token:
                params.append(("pageToken", page_token))
            data = await self._get(user, params)
            out.items.extend(data.get("items") or [])
            page_token = data.get("nextPageToken")
            if not page_token:
                out.next_sync_token = data.get("nextSyncToken")
                return out
        log.warning("calendar listing cut at page limit", mailbox=user, pages=MAX_PAGES)
        return out

    async def upcoming_instances(
        self, user: str, *, time_min: datetime, time_max: datetime
    ) -> list[dict]:
        """Occurrences overlapping [time_min, time_max), series expanded."""
        params: list[tuple[str, str]] = [
            ("singleEvents", "true"),
            ("orderBy", "startTime"),
            ("showDeleted", "false"),
            ("timeMin", _rfc3339(time_min)),
            ("timeMax", _rfc3339(time_max)),
            ("maxResults", str(PAGE_SIZE)),
        ]
        data = await self._get(user, params)
        return list(data.get("items") or [])
