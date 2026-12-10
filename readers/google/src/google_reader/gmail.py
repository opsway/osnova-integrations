"""Async Gmail REST client.

The scope and message format both come from Settings, so one flag decides what
this client can reach:

  INCLUDE_BODIES=false  gmail.metadata, format=metadata with a header allowlist.
                        Bodies are not obtainable — Google rejects format=full
                        under this scope, so a bug cannot leak content.
                        messages.list must not pass `q`.

  INCLUDE_BODIES=true   gmail.readonly, format=full. Returns the whole message
                        including bodies. `q` becomes available, which lets
                        reconcile bound its listing by date.

The client never fetches attachment content. `messages.attachments.get` is not
called anywhere, so attachment bytes stay in Gmail regardless of scope.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx
import structlog
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from . import participants
from .auth import Impersonator
from .config import Settings
from .models import METADATA_HEADERS

log = structlog.get_logger(__name__)

GMAIL_API = "https://gmail.googleapis.com/gmail/v1"


class GmailError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"gmail api error [{status}]: {body[:400]}")
        self.status = status
        self.body = body


class HistoryTooOldError(GmailError):
    """history.list returned 404 — the change log no longer reaches our checkpoint.

    Expected, not exceptional. See ingest.sync_mailbox for the recovery path.
    """


class MailboxUnavailableError(GmailError):
    """The mailbox cannot be read at all: user suspended, deleted, or not licensed.

    Also what a Google Group looks like — Groups have no impersonable mailbox,
    so a collaborative inbox lands here rather than returning empty.
    """


class RateLimited(GmailError):
    """429 / rate-limit-exceeded. Retryable."""


class TransientGmailError(GmailError):
    """5xx. Retryable."""


@dataclass
class HistoryPage:
    added: list[dict]
    next_page_token: str | None
    history_id: str | None


class GmailClient:
    def __init__(
        self,
        impersonator: Impersonator,
        client: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self._imp = impersonator
        self._http = client
        self._settings = settings
        self._scope = settings.gmail_scope
        self._per_user_concurrency = settings.per_user_concurrency
        self._sems: dict[str, asyncio.Semaphore] = {}
        log.info(
            "gmail client configured",
            scope=self._scope,
            message_format=settings.message_format,
            bodies=settings.include_bodies,
        )

    def _sem(self, user: str) -> asyncio.Semaphore:
        # Gmail's per-user quota is the binding constraint, not the per-project
        # one. Cap in-flight requests per mailbox and parallelise across
        # mailboxes instead.
        if user not in self._sems:
            self._sems[user] = asyncio.Semaphore(self._per_user_concurrency)
        return self._sems[user]

    @retry(
        retry=retry_if_exception_type((RateLimited, TransientGmailError, httpx.TransportError)),
        wait=wait_exponential_jitter(initial=1, max=60),
        stop=stop_after_attempt(6),
        reraise=True,
    )
    async def _call(
        self,
        user: str,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> dict:
        token = await self._imp.token_for(user, [self._scope])
        async with self._sem(user):
            resp = await self._http.request(
                method,
                f"{GMAIL_API}{path}",
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}"},
            )

        if resp.status_code < 400:
            return resp.json() if resp.content else {}

        body = resp.text
        if resp.status_code == 401:
            # Token rejected. Drop it so the retry re-mints rather than
            # replaying the same dead credential.
            self._imp.forget(user, [self._scope])
            raise TransientGmailError(resp.status_code, body)
        if resp.status_code == 403 and "rateLimitExceeded" in body:
            raise RateLimited(resp.status_code, body)
        if resp.status_code == 429:
            raise RateLimited(resp.status_code, body)
        if resp.status_code == 404 and "/history" in path:
            raise HistoryTooOldError(resp.status_code, body)
        if resp.status_code in (400, 403) and (
            "failedPrecondition" in body or "not authorized" in body.lower()
        ):
            raise MailboxUnavailableError(resp.status_code, body)
        if resp.status_code >= 500:
            raise TransientGmailError(resp.status_code, body)
        raise GmailError(resp.status_code, body)

    # -- reads ------------------------------------------------------------

    async def get_profile(self, user: str) -> dict:
        """Cheap. Returns the mailbox's current historyId — the recovery anchor."""
        return await self._call(user, "GET", f"/users/{user}/profile")

    async def get_message(self, user: str, message_id: str) -> dict:
        """Fetch one message in the format this deployment is scoped for.

        format=metadata returns headers only and is all gmail.metadata permits.
        format=full returns the whole MIME tree including body data, and Google
        rejects it outright unless the token carries gmail.readonly.
        """
        params = [("format", self._settings.message_format)]
        if self._settings.message_format == "metadata":
            # The allowlist only applies to metadata format; with full, Gmail
            # returns every header and metadataHeaders is ignored.
            wanted = list(METADATA_HEADERS)
            if self._settings.excluded_participants:
                wanted += [h for h in participants.PARTICIPANT_HEADERS if h not in wanted]
            params += [("metadataHeaders", h) for h in wanted]
        return await self._call(
            user, "GET", f"/users/{user}/messages/{message_id}", params=params
        )

    # Retained name for the metadata-only call path used by callers that only
    # ever want headers, regardless of deployment mode.
    async def get_metadata(self, user: str, message_id: str) -> dict:
        return await self.get_message(user, message_id)

    async def list_labels(self, user: str) -> dict[str, str]:
        """The mailbox's labels, id -> name.

        Label ids are per mailbox ("Label_12" is a different label in every
        mailbox), so a consumer cannot read them; the names are what a person
        chose. Allowed by gmail.metadata and gmail.readonly alike: no new scope.
        """
        data = await self._call(user, "GET", f"/users/{user}/labels")
        return {
            str(lb["id"]): str(lb.get("name") or lb["id"])
            for lb in data.get("labels") or []
            if lb.get("id")
        }

    async def get_thread(self, user: str, thread_id: str) -> dict:
        """Fetch a whole thread. Only callable when bodies are in scope.

        This is the one call in the client that reads mail from **before
        go-live**: a reply arriving today returns its parents whenever they were
        sent. the forward-only claim is scoped because of it,
        so the guard below is a scope check, not a convenience — under
        gmail.metadata Google would reject format=full anyway, and calling this
        with thread context disabled would read history nothing asked for.
        """
        if not self._settings.thread_context_enabled:
            raise RuntimeError(
                "get_thread called with thread context disabled; this would read "
                "pre-go-live mail the deployment has not opted into"
            )
        return await self._call(
            user,
            "GET",
            f"/users/{user}/threads/{thread_id}",
            params=[("format", "full")],
        )

    async def get_thread_headers(
        self, user: str, thread_id: str, headers: tuple[str, ...]
    ) -> dict:
        """A thread's headers, no body (format=metadata, allowed under either scope).

        Reads headers of mail from before go-live, like get_thread, but only to
        decide what not to publish (participants.py); nothing of it is published.
        """
        return await self._call(
            user,
            "GET",
            f"/users/{user}/threads/{thread_id}",
            params=[("format", "metadata"), *(("metadataHeaders", h) for h in headers)],
        )

    async def list_message_ids(
        self,
        user: str,
        *,
        page_token: str | None = None,
        max_results: int = 500,
        label_ids: list[str] | None = None,
        q: str | None = None,
    ) -> tuple[list[str], str | None]:
        """Page message ids, newest first.

        `q` is only sent when the deployment's scope permits it. Under
        gmail.metadata Google rejects the parameter, so passing it there would
        turn every recovery into a hard failure — hence the guard rather than
        trusting callers.
        """
        params: list[tuple[str, str]] = [("maxResults", str(max_results))]
        if page_token:
            params.append(("pageToken", page_token))
        for lid in label_ids or []:
            params.append(("labelIds", lid))
        if q:
            if self._settings.supports_search_query:
                params.append(("q", q))
            else:
                log.debug("dropping q param: not permitted under gmail.metadata", q=q)
        data = await self._call(user, "GET", f"/users/{user}/messages", params=params)
        ids = [m["id"] for m in data.get("messages") or []]
        return ids, data.get("nextPageToken")

    async def history(
        self,
        user: str,
        start_history_id: str,
        *,
        page_token: str | None = None,
    ) -> HistoryPage:
        params: list[tuple[str, str]] = [
            ("startHistoryId", start_history_id),
            ("maxResults", "500"),
        ]
        # messageAdded only. Deletions are deliberately not requested.
        # Narrowing historyTypes also shrinks what has to be paged.
        params.append(("historyTypes", "messageAdded"))
        if page_token:
            params.append(("pageToken", page_token))

        data = await self._call(user, "GET", f"/users/{user}/history", params=params)

        added: list[dict] = []
        for entry in data.get("history") or []:
            for a in entry.get("messagesAdded") or []:
                if a.get("message"):
                    added.append(a["message"])

        return HistoryPage(
            added=added,
            next_page_token=data.get("nextPageToken"),
            history_id=data.get("historyId"),
        )

    # -- watch ------------------------------------------------------------

    async def watch(self, user: str, topic: str) -> dict:
        """Register push notifications. Returns {historyId, expiration}.

        expiration is epoch millis, max ~7 days out. Nothing tells you when it
        lapses — Gmail simply stops publishing — so watch.py renews daily.
        """
        return await self._call(
            user,
            "POST",
            f"/users/{user}/watch",
            json_body={"topicName": topic, "labelFilterBehavior": "include"},
        )

    async def stop_watch(self, user: str) -> None:
        await self._call(user, "POST", f"/users/{user}/stop")
