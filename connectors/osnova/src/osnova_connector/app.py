"""The OSNOVA connector's HTTP service (README.md).

    POST /push/email   a Pub/Sub push from `message-ingested` (the email reader's records)
    POST /push/jira    a Pub/Sub push from `jira-changed` (jira-sync's change sets)
    POST /push/calendar a Pub/Sub push from `calendar-ingested` (google-reader's calendar changes)
    POST /push/grain   a Pub/Sub push from `grain-ingested` (grain-sync's recording changes)
    POST /push/github  a Pub/Sub push from `github-ingested` (readers/github's webhook deliveries)
    POST /push/orc     a Pub/Sub push from `orc-ingested` (readers/orc's trials on OpsWay's AI key,
                       org tokens close to expiry, ORC's own expiring certificates,
                       domains and keys, and task rooms' ended turns)
    POST /push/jira-support  a Pub/Sub push from `jira-changed` on its own subscription
                       (`jira-changed-support`): OSNOVA support tickets, to each client's own
                       Mind (support.py)
    GET  /healthz

Each push is checked (Pub/Sub's OIDC token: Google's signature, the push service account, this
service as audience), decoded, mapped to an OSNOVA event and sent to Mind's ingest with the
deployment's Mind token (a support ticket: to its client's Mind, with that client's token).
204: done with it, whatever became of it; 503: Mind didn't take it, so Pub/Sub tries again
and, after its last try, dead-letters it. Logs carry outcomes only, never content.

A deployment hears only its own streams (`STREAMS`), and one for another OSNOVA instance only its
listed people's records (`MAILBOXES`, allowlist.py): anything else is 204, never sent.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import httpx
import structlog
from fastapi import FastAPI, Request, Response
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from . import allowlist, support
from . import email as email_map
from . import gcal as calendar_map
from . import github as github_map
from . import grain as grain_map
from . import jira as jira_map
from . import orc as orc_map
from .config import Settings

log = structlog.get_logger("osnova_connector")


@lru_cache
def get_settings() -> Settings:
    """The service's settings, read once."""
    return Settings()  # type: ignore[call-arg]


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Read at start: a missing or wrong setting stops the service there, not at the first push.
    get_settings()
    yield

app = FastAPI(lifespan=lifespan)


def push_refusal(authorization: str | None, s: Settings) -> str | None:
    """Why a push isn't Pub/Sub's own, or None."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return "no token"
    try:
        claims = id_token.verify_oauth2_token(
            authorization.split(" ", 1)[1], google_requests.Request(), audience=s.push_audience
        )
    except ValueError as error:
        return f"invalid token: {str(error)[:80]}"
    if claims.get("email") != s.push_service_account or not claims.get("email_verified"):
        return "not the push service account"
    return None


def decode(envelope: dict) -> dict | None:
    """A push's message data as JSON: gzipped when the publisher compressed it."""
    message = envelope.get("message") or {}
    data = message.get("data")
    if not data:
        return None
    raw = base64.b64decode(data)
    if (message.get("attributes") or {}).get("content_encoding") == "gzip":
        raw = gzip.decompress(raw)
    return json.loads(raw)


@dataclass(frozen=True)
class Mind:
    """A Mind's ingest and its token, together: a token goes only with its own Mind's URL."""

    url: str
    token: str


async def observe(
    event: dict,
    s: Settings,
    client: httpx.AsyncClient | None = None,
    *,
    mind: Mind | None = None,
) -> str:
    """Into Mind (the deployment's, or `mind`): "ok", "refused" (for good), or raises (try
    again). A redirect is never followed: the token goes to that host only."""
    mind = mind or Mind(s.mind_url, s.mind_token)
    t = event.get("t") or ""
    try:
        history = datetime.now(UTC) - datetime.fromisoformat(t.replace("Z", "+00:00")) > timedelta(
            hours=s.live_hours
        )
    except ValueError:
        history = False
    body = {"events": [event], **({"backfill": True} if history else {})}
    url = f"{mind.url.rstrip('/')}/v1/observe"
    owned = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        r = await client.post(
            url,
            json=body,
            headers={"authorization": f"Bearer {mind.token}"},
            follow_redirects=False,
        )
    finally:
        if owned:
            await client.aclose()
    if r.status_code == 400:
        return "refused"
    r.raise_for_status()
    answer = r.json()
    if isinstance(answer, list):
        return "refused" if answer and "error" in answer[0] else "ok"
    return "ok" if event["id"] in (answer.get("accepted") or []) else "refused"


async def handle(
    kind: str, envelope: dict, s: Settings, client: httpx.AsyncClient | None = None
) -> tuple[int, str]:
    """One push: the status for Pub/Sub, and the outcome to log."""
    listed = s.mailbox_list
    refused = allowlist.stream_refusal(kind, s.stream_set, listed)
    if refused:
        return 204, refused
    try:
        record = decode(envelope)
    except (ValueError, OSError):
        record = None
    if not record:
        return 204, "not a record"
    # Before any mapping: a deployment that lists its people sends no one else's record.
    refused = allowlist.record_refusal(kind, record, listed)
    if refused:
        return 204, refused
    # Events a record brings beside its own (a meeting's action items, for direct asks).
    also: list[dict] = []
    if kind == "email":
        if not record.get("gmail_id") or not record.get("mailbox"):
            return 204, "not an email record"
        if email_map.noise(record):
            return 204, "noise"
        if email_map.is_private(record):
            return 204, "private"
        event = email_map.to_event(record, s.instance)
    elif kind == "calendar":
        if not record.get("kind") or not record.get("key_hash"):
            return 204, "not a calendar record"
        if record.get("kind") == calendar_map.WITHDRAWN:
            return 204, "withdrawn"
        if calendar_map.for_graph_only(record):
            return 204, "graph only"
        if calendar_map.is_private(record):
            return 204, "private"
        event = calendar_map.to_event(record, s.instance)
        if not event:
            return 204, "no event"
    elif kind == "grain":
        if not record.get("recording_id") or not record.get("kind"):
            return 204, "not a recording record"
        if record.get("kind") in grain_map.NOT_FOR_MIND:
            return 204, "not for Mind"
        event = grain_map.to_event(record, s.instance)
        if not event:
            return 204, "no event"
        # Its action items given to people, each an event of its own (direct asks).
        also = grain_map.action_events(record, s.instance)
    elif kind == "github":
        if not record.get("event") or not isinstance(record.get("payload"), dict):
            return 204, "not a GitHub record"
        event = github_map.to_event(record, s.instance, s.jira_site, s.domains, s.commenting_app,
                                    s.green_workflow_set)
        if not event:
            return 204, "no event"
    elif kind == "orc" and record.get("kind") == orc_map.EXPIRY_KIND:
        if not record.get("platform_uid") or not record.get("item_id"):
            return 204, "not an ORC expiry record"
        events = orc_map.expiry_events(record)
        if not events:
            return 204, "no event"
        event, also = events[0], events[1:]
    elif kind == "orc" and record.get("kind") == orc_map.TASK_EVENT_KIND:
        if not isinstance(record.get("room"), dict) or not record["room"].get("uid") \
                or not record.get("created_at"):
            return 204, "not an ORC task record"
        events, why = orc_map.task_events(record, s.instance, s.jira_site, s.domains,
                                          s.task_clients, s.orc_task_importance)
        if not events:
            return 204, why or "no event"
        event, also = events[0], events[1:]
    elif kind == "orc" and record.get("kind") == orc_map.TOKEN_KIND:
        if not record.get("org_uid") or not record.get("token_id"):
            return 204, "not an ORC token record"
        events = orc_map.token_events(record, s.orc_superseded_tokens)
        if not events:
            return 204, "no event"
        event, also = events[0], events[1:]
    elif kind == "orc":
        if not record.get("org_uid") or not isinstance(record.get("flags"), dict):
            return 204, "not an ORC record"
        # A record makes no event, or several (a trial at 80 % of its budget a week before its
        # last day): the first is the record's event, the rest ride along.
        events = orc_map.to_events(record)
        if not events:
            return 204, "no event"
        event, also = events[0], events[1:]
    else:
        event = jira_map.to_event(record, s.instance)
        if not event:
            return 204, "no event"
    if not s.mind_token:
        return 503, "no Mind token"
    outcomes = []
    # The record's event first, then any it brings (a meeting's action items): a failure is tried
    # again whole, and Mind keeps one of each id.
    for one in [event, *also]:
        try:
            outcomes.append(await observe(one, s, client))
        except httpx.LocalProtocolError:
            # The request couldn't even be built: an invalid header, in practice the token.
            return (
                503,
                "Mind didn't take it: the request to Mind is malformed (check the Mind token)",
            )
        except (httpx.HTTPError, ValueError) as error:
            return 503, f"Mind didn't take it: {type(error).__name__}"
    return 204, "ingested" if outcomes[0] == "ok" else "refused"


async def handle_support(
    envelope: dict,
    s: Settings,
    client: httpx.AsyncClient | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """One push of `jira-changed-support`: a support ticket's change to each client it is for
   503 when any of them didn't take it: Pub/Sub sends it again, and a client
    that did take it keeps one of each id. The outcome names instances, never a token."""
    refused = allowlist.stream_refusal("jira-support", s.stream_set, s.mailbox_list)
    if refused:
        return 204, refused
    try:
        record = decode(envelope)
    except (ValueError, OSError):
        record = None
    if not record:
        return 204, "not a record"
    clients = s.support_clients
    keys = support.targets(record, s.jira_site, s.support_project, clients)
    if not keys:
        return 204, "not a client's ticket"
    # The same event OpsWay's Mind gets, its people by name only.
    event = jira_map.to_event(support.without_addresses(record), keys[0])
    if not event:
        return 204, "no event"
    event = support.for_client(event)

    async def one(key: str) -> tuple[bool, str]:
        c = clients[key]
        token = support.token(c, environ)
        if not token:
            return False, f"no Mind token for {key}"
        try:
            # Clients are tried at once, each bounded, so a push answers well inside Pub/Sub's
            # 60 s ack deadline however many clients a ticket is for.
            done = await asyncio.wait_for(
                observe(event, s, client, mind=Mind(c.mind_url, token)),
                timeout=s.support_timeout,
            )
        except httpx.LocalProtocolError:
            return False, f"{key}'s Mind didn't take it: the request is malformed (check its token)"
        except (httpx.HTTPError, ValueError, TimeoutError) as error:
            return False, f"{key}'s Mind didn't take it: {type(error).__name__}"
        return True, f"{key} {'ingested' if done == 'ok' else 'refused'}"

    # Every client is tried, then the push is retried if any failed: those that took it keep one
    # of each id.
    results = await asyncio.gather(*(one(k) for k in keys))
    outcome = ", ".join(said for _, said in results)
    return (204 if all(ok for ok, _ in results) else 503), outcome


async def _push(kind: str, request: Request) -> Response:
    refused = push_refusal(request.headers.get("authorization"), get_settings())
    if refused:
        log.warning("push refused", kind=kind, why=refused)
        return Response(status_code=401)
    try:
        envelope = await request.json()
    except ValueError:
        return Response(status_code=400)
    if kind == "jira-support":
        status, outcome = await handle_support(envelope, get_settings())
    else:
        status, outcome = await handle(kind, envelope, get_settings())
    log.info(
        "push", kind=kind, outcome=outcome, status=status, attempt=envelope.get("deliveryAttempt")
    )
    return Response(status_code=status)


@app.post("/push/email")
async def push_email(request: Request) -> Response:
    return await _push("email", request)


@app.post("/push/jira")
async def push_jira(request: Request) -> Response:
    return await _push("jira", request)


@app.post("/push/calendar")
async def push_calendar(request: Request) -> Response:
    return await _push("calendar", request)


@app.post("/push/grain")
async def push_grain(request: Request) -> Response:
    return await _push("grain", request)


@app.post("/push/github")
async def push_github(request: Request) -> Response:
    return await _push("github", request)


@app.post("/push/orc")
async def push_orc(request: Request) -> Response:
    return await _push("orc", request)


@app.post("/push/jira-support")
async def push_jira_support(request: Request) -> Response:
    return await _push("jira-support", request)


@app.get("/healthz")
async def healthz() -> dict:
    return {
        "ok": True,
        "mind_token": bool(get_settings().mind_token),
        # Each client's token is set (never the token itself).
        "support": {k: bool(support.token(c)) for k, c in get_settings().support_clients.items()},
        # How many people a deployment for another instance lists (0: everyone), never who.
        "mailboxes": len(get_settings().mailbox_list),
        "streams": [k for k in allowlist.STREAMS if k in get_settings().stream_set],
    }
