"""Grain public API v2 client. Read-only, cursor-paginated, retried.

Three endpoints:

    POST /_/public-api/v2/recordings                  the listing, with participants
    GET  /_/public-api/v2/recordings/{id}/transcript  what was said, per changed recording
    POST /_/public-api/v2/users                       the workspace roster, as a credential probe

The structure of the sync comes from the first. The second is new, and reverses
what used to be this module's loudest claim — which is the argument
rather than the announcement. The third exists for the same reason `sync/jira`
calls `/myself`: every other failure is ambiguous until it is known that the
token works at all, and "no recordings" and "no access" are the same shape of
answer from a listing endpoint.

**The transcript call is per *changed* recording, never per listed one.** That
is the whole of what keeps this affordable: the corpus is thousands of recordings
and the budget is 300 requests a minute for the entire workspace, so a transcript
per listing row is a guaranteed 429 storm and a day of it. `ingest.run` asks
only for the meetings the digest says moved, and `TRANSCRIPT_MAX` is the
backstop for the run that thinks everything moved.

**And it is best-effort, by construction.** A recording still processing has no
transcript yet, and a transcript that cannot be read must not cost the graph its
record of the meeting. So `transcript()` answers `None` where the listing would
raise, and the meeting is published without one.

**What is still not asked for.** `private_notes` — it is Personal-API-only and
this token is a workspace one, so asking would earn a 400 for something nobody
wants anyway — and `hubspot` and `screenshares`, which name systems this graph
does not model. `download` is never called: the media itself is Grain's.

Authentication is a bearer token plus a **pinned** `Public-Api-Version` header.
Grain versions its public API by date and serves the version the caller names; a
client that omits it gets whatever is current, which means behaviour changes when
Grain ships rather than when we deploy.
"""

from __future__ import annotations

import asyncio
from time import monotonic
from typing import Any

import httpx
import structlog
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

log = structlog.get_logger("grain_sync.grain")

API = "/_/public-api/v2"

# Grain allows 300 requests a minute across all endpoints — the whole workspace's
# budget, not this job's. That mattered from the first live run: the corpus is
# thousands of recordings, Grain pages them about eighteen at a time, and a full
# listing is hundreds of requests. Sent as fast as httpx could, it earned 429s
# and recovered by backing off, which works and is bad manners: the budget is
# shared with everything else holding a token.
#
# So requests are paced — and the pace is **read from the response**, not guessed
# at, because guessing was tried and was wrong. A fixed 240/minute still earned a
# 429 on nearly every page of a full sweep, with `x-ratelimit-remaining: 0` and
# `Retry-After: 1`: whatever governs this endpoint is stricter than the documented
# figure, and no constant chosen from a document would have matched it.
#
# So the client keeps a floor and then obeys what it is told: when the response
# says how much budget is left, and it is nearly gone, it waits out the window
# before asking again rather than spending the next request on a refusal. The
# retry stays as the backstop for the 429 that arrives anyway — the budget belongs
# to the workspace and something else may be spending it.
RATE_LIMIT_PER_MINUTE = 300
# The floor, not the target. Slow enough that a windowed run costs nothing and a
# sweep is bounded, fast enough that the header does the real work.
MIN_REQUEST_INTERVAL = 60.0 / 120
# Below this many remaining, wait for the window rather than probing it.
LOW_BUDGET = 2
# How long a window is when the server does not say. `Retry-After` is preferred.
WINDOW_SECONDS = 1.0

# What the listing is asked for. The first two decide what is *stored* — every
# key is a deliberate decision recorded in `models.py`. The rest is generated
# content, which reaches the lane envelope and never the mirrored record: see
# `models.Envelope.content`.
INCLUDE = {
    "participants": True,
    # `ical_uid` and the scheduled window. Cheap, and the only field that could
    # ever join a meeting to a calendar invitation — which is how a meeting will
    # eventually reach a project without anybody guessing from its title.
    "calendar_event": True,
    # Grain's own reading of the call. Free — they ride the listing response, so
    # unlike the transcript they cost no request at all — and they are the part an
    # analyst reads first: a summary and a list of action items is how "was this
    # owned by anybody" gets answered without reading an hour of speech.
    "ai_summary": True,
    "ai_action_items": True,
    # A person's judgement inside Grain, and `models.py` named this "the natural
    # home of the evidence quote when extraction exists. Worth revisiting then,
    # not before." Extraction exists now, so this is that revisit.
    "highlights": True,
    # Which of Grain's sensitivity rules classified the meeting (API 2026-10-01).
    # Each match carries a `snippet` of what was said and a `matched_label`; both
    # are cut here, at the client, by `narrow_sensitivity` — only the rule's name
    # and kind leave this module, for the grain-ingested record.
    "sensitivity_matches": True,
}

# What survives of a sensitivity match. Not the snippet (speech), not the label (a
# person or meeting type), not timestamps or scores.
SENSITIVITY_MATCH_KEPT = ("rule_name", "rule_kind")


def narrow_sensitivity(node: dict[str, Any]) -> dict[str, Any]:
    """A recording with each `sensitivity_matches` entry cut to its rule name and kind."""
    matches = node.get("sensitivity_matches")
    if isinstance(matches, list):
        node["sensitivity_matches"] = [
            {k: m.get(k) for k in SENSITIVITY_MATCH_KEPT if m.get(k) is not None}
            for m in matches if isinstance(m, dict)
        ]
    return node

# The cap on transcript calls in one run. Not a tuning knob — a blast radius.
# `FULL=1` marks every recording stale, and without this that run would ask
# Grain for thousands of transcripts at 300 requests a minute for the whole workspace.
# When the cap bites the run says so and publishes the rest without transcripts,
# which is a thin answer rather than a wrong one.
TRANSCRIPT_MAX = 400


class GrainError(RuntimeError):
    """A call that cannot be retried into success."""


class Throttled(RuntimeError):
    """429 or 5xx — worth another attempt."""


class GrainClient:
    def __init__(self, token: str, *, base_url: str = "https://api.grain.com",
                 api_version: str = "2026-10-01", timeout: float = 60.0,
                 pace: float = MIN_REQUEST_INTERVAL) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={
                # The credential. Never logged, never in a query string where it
                # would reach an access log.
                "Authorization": f"Bearer {token}",
                "Public-Api-Version": api_version,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=timeout,
        )
        self._api_version = api_version
        self._pace = pace
        self._last_request = 0.0
        # Set from `x-ratelimit-remaining`: how long to hold off before the next
        # request, over and above the floor. Cleared once served.
        self._hold = 0.0
        self.requests = 0

    async def __aenter__(self) -> GrainClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    @retry(
        retry=retry_if_exception_type(Throttled),
        wait=wait_exponential(multiplier=2, min=2, max=60),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    async def _call(self, method: str, path: str,
                    body: dict[str, Any] | None = None) -> Any:
        # Paced, not throttled-and-recovered. The retry below is for the 429 that
        # arrives anyway — because the budget is the workspace's and something
        # else may be spending it — rather than the mechanism for staying inside
        # the limit.
        wait = max(self._pace - (monotonic() - self._last_request), self._hold)
        if wait > 0:
            await asyncio.sleep(wait)
        self._hold = 0.0
        self._last_request = monotonic()
        r = await self._client.request(method, path, json=body)

        # What the server just said about the budget. Acted on *before* the next
        # request rather than after the refusal it would otherwise earn.
        remaining = r.headers.get("x-ratelimit-remaining")
        if remaining is not None and remaining.isdigit() and int(remaining) <= LOW_BUDGET:
            after = r.headers.get("Retry-After")
            self._hold = float(after) if (after or "").isdigit() else WINDOW_SECONDS
        self.requests += 1
        if r.status_code == 429 or r.status_code >= 500:
            # Grain sends `Retry-After` on 429 alongside `x-ratelimit-remaining`.
            # The exponential wait below is the floor, not a replacement:
            # ignoring the header is how a sync earns a longer ban than the one
            # it was given.
            log.warning("throttled", status=r.status_code, path=path,
                        retry_after=r.headers.get("Retry-After"),
                        remaining=r.headers.get("x-ratelimit-remaining"))
            raise Throttled(f"{r.status_code} on {path}")
        if r.status_code == 401:
            raise GrainError(
                "401 from Grain — the token was rejected. It must be a Workspace or "
                "Personal Access Token from grain.com/app/settings/integrations?tab=api, "
                "sent as a bearer. A workspace token is what this sync needs."
            )
        if r.status_code == 403:
            raise GrainError(
                f"403 on {path} — the token is valid and not permitted to do this. A "
                "personal token cannot read the workspace listing."
            )
        if r.status_code == 404:
            raise GrainError(f"404 on {path} — no such recording, or not visible to this token")
        if r.status_code >= 400:
            raise GrainError(f"{r.status_code} on {path}: {r.text[:200]}")
        if not r.content:
            raise GrainError(f"{r.status_code} on {path} with an empty body")
        return r.json()

    async def users(self) -> list[dict[str, Any]]:
        """The workspace roster. Proof the credential works, before anything depends on it.

        Not used to resolve identities. A participant with no address is *not*
        matched against this list by name, and that is the rule's second half: a
        full-name match against twelve seats is nearly always right and cannot be
        checked, which makes it a judgement wearing a fact's clothes. The list is
        logged so the size of the internal side is visible in the run.
        """
        out = await self._call("POST", f"{API}/users", {})
        return out.get("users") or []

    async def recordings(self, *, since: str = "",
                         max_pages: int = 500) -> list[dict[str, Any]]:
        """Every recording the token can see, newest first, followed to the end.

        Cursor-paginated: the response carries a `cursor` when more remain, and
        the same body plus that cursor fetches the next page. There is no total
        and no page count, which is why `max_pages` exists — a cursor that never
        empties is a bug in someone's pagination and must not be an infinite loop
        in ours.

        **The body carries `cursor`, `filter` and `include`, and nothing else.**
        The request schema is closed, and it says so precisely:

            400 bad_request — Schema does not allow additional properties.
                              At path: #/limit. Value was: 50

        So there is no page size to choose: Grain decides how many it returns and
        the cursor is followed to the end. `limit` is a parameter of Grain's *MCP*
        tooling, not of this endpoint, and the two documentations are easy to read
        as one.

        **The full listing every run, not a window.** The deletion half of the
        diff is *what the graph holds and the source does not*, so a windowed
        listing would report the entire back catalogue as gone. `since` exists to
        bound a deliberate first run, and the caller disables tombstoning while it
        is set — see `ingest.run`.
        """
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        body: dict[str, Any] = {"include": INCLUDE}
        if since:
            # Grain's own documentation contradicts itself on which bound is
            # which — the parameter table glosses `before_datetime` as
            # "recordings after date". `after_datetime` is a lower bound, which is
            # both the sane reading and what Grain's MCP tooling documents, and it
            # is the only one used here.
            body["filter"] = {"after_datetime": since}
        for page in range(max_pages):
            payload = dict(body)
            if cursor:
                payload["cursor"] = cursor
            data = await self._call("POST", f"{API}/recordings", payload)
            # `recordings` in the documented v2 shape; `list` is what the
            # deployed API answered when this was written. Accept both rather
            # than have the sync return zero recordings, cleanly, forever.
            got = data.get("recordings")
            if got is None:
                got = data.get("list") or []
            out.extend(narrow_sensitivity(n) for n in got if isinstance(n, dict))
            cursor = data.get("cursor")
            if not cursor or not got:
                break
            if page == max_pages - 1:
                raise GrainError(
                    f"the listing did not terminate within {max_pages} pages "
                    f"({len(out)} recordings so far). Raise max_pages only after "
                    "checking that the cursor is advancing."
                )
        log.info("listed", recordings=len(out), requests=self.requests)
        return out

    async def transcript(self, recording_id: str) -> list[dict[str, Any]] | None:
        """What was said, as Grain segmented it. `None` when there is none to read.

        `GET …/recordings/{id}/transcript`, which takes no parameters and answers
        a bare JSON array — not an object wrapping one. Both shapes are accepted
        anyway, for the reason `recordings()` accepts `recordings` *and* `list`:
        this API has already answered in an undocumented shape once, and reading
        only the documented one is how a field is lost silently.

        Each segment is `{start, end, text, speaker, participant_id}`, with the
        times in milliseconds and `speaker` a display name. `participant_id` is
        the per-recording id `models.Participant` carries, so a segment can be
        attributed to a participant row — including to one this sync refused to
        mint an account for, which is the only place an unresolved label is
        attached to actual speech.

        **Never raises for a missing transcript, and that is deliberate.** A
        recording Grain is still processing answers 404 here while appearing
        perfectly in the listing, and a call that is merely unreadable must not
        cost the graph its record that the meeting happened. A 401 still raises:
        that is the credential, and it is wrong for every call rather than this
        one.
        """
        try:
            data = await self._call("GET", f"{API}/recordings/{recording_id}/transcript")
        except GrainError as exc:
            if "404" in str(exc) or "403" in str(exc):
                log.info("no transcript", recording=recording_id, reason=str(exc)[:60])
                return None
            raise
        if isinstance(data, list):
            segments = data
        elif isinstance(data, dict):
            segments = data.get("transcript") or data.get("segments") or []
        else:
            segments = []
        return [s for s in segments if isinstance(s, dict)] or None

    async def recording(self, recording_id: str) -> dict[str, Any] | None:
        """One recording, for a targeted `resync`.

        Returns `None` for a recording that is gone or invisible, rather than
        raising: a resync naming a deleted meeting is a question with an answer,
        not a failure. Distinguishing *deleted* from *invisible to this token* is
        not possible here and is not attempted — so neither is
        tombstoned on the strength of this call.
        """
        try:
            data = await self._call("POST", f"{API}/recordings/{recording_id}",
                                    {"include": INCLUDE})
        except GrainError as exc:
            if "404" in str(exc):
                log.warning("not visible", recording=recording_id)
                return None
            raise
        node = data.get("recording") or data or None
        return narrow_sensitivity(node) if isinstance(node, dict) else node
