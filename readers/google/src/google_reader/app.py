"""HTTP surface. Every trigger enters here.

    POST /push                    Gmail push via Pub/Sub (the only event trigger)
    POST /cron/watch-renew        daily   — renew watches before they lapse
    POST /cron/directory-sync     daily   — new hires, departures, opt-outs
    POST /cron/reconcile-sweep    weekly  — advance every checkpoint, catch drift
    POST /cron/freshness-check    hourly  — detect silently lapsed watches
    POST /cron/calendar-sync      5 min   — calendar changes + "starting soon"
    POST /admin/backfill          manual  — first load or forced rescan
    GET  /healthz  /readyz

The service runs with --no-allow-unauthenticated, so Cloud Run has already
verified the OIDC signature of anything that reaches this process. The caller
allowlist below is defence in depth, not the primary control.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from contextlib import asynccontextmanager

import httpx
import structlog
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from pydantic import BaseModel

from . import metrics, watch
from .auth import Impersonator
from .calendar_state import CalendarStore
from .calendar_sync import CalendarSync
from .config import Settings, get_settings
from .directory import DirectorySync
from .embed import Embedder
from .gcalendar import CalendarClient
from .gmail import GmailClient
from .ingest import Ingestor
from .publisher import Publisher
from .state import StateStore

log = structlog.get_logger(__name__)


def _configure_logging(level: str) -> None:
    logging.basicConfig(level=level.upper(), format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            # Cloud Logging parses JSON on stdout and lifts the fields, which
            # is what makes the metrics module work without extra plumbing.
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[level.upper()]
        ),
    )


class Deps:
    """Process-wide singletons."""

    settings: Settings
    http: httpx.AsyncClient
    impersonator: Impersonator
    gmail: GmailClient
    state: StateStore
    publisher: Publisher
    # None when EMBED_PROJECT is unset: records publish without vectors, which
    # is unsearchable rather than broken.
    embedder: Embedder | None
    ingestor: Ingestor
    directory: DirectorySync
    # None unless CALENDAR_ENABLED: the calendar lane is off by default.
    calendar: CalendarSync | None
    calendar_store: CalendarStore | None


deps = Deps()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    _configure_logging(settings.log_level)

    deps.settings = settings
    # How many, never which: the list itself names who we keep out.
    log.info("participant exclusion", entries=len(settings.excluded_participants))
    deps.http = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=40),
    )
    deps.impersonator = Impersonator(settings.reader_sa_email, deps.http)
    deps.gmail = GmailClient(deps.impersonator, deps.http, settings)
    deps.state = StateStore(settings.identity_project_id)
    deps.publisher = Publisher(
        settings.ingested_topic_path,
        compress_above_bytes=settings.compress_above_bytes,
    )
    deps.embedder = (
        Embedder(settings.embed_project, settings.embed_region, settings.embed_model)
        if settings.embedding_enabled
        else None
    )
    deps.ingestor = Ingestor(
        deps.gmail, deps.state, deps.publisher, settings, deps.embedder
    )
    deps.directory = DirectorySync(
        deps.impersonator, deps.http, deps.state, settings
    )
    deps.calendar = None
    deps.calendar_store = None
    if settings.calendar_enabled:
        deps.calendar_store = CalendarStore(settings.identity_project_id)
        deps.calendar = CalendarSync(
            CalendarClient(deps.impersonator, deps.http, settings),
            deps.calendar_store,
            Publisher(
                settings.calendar_topic_path,
                compress_above_bytes=settings.compress_above_bytes,
            ),
            deps.state,
            settings,
        )

    log.info(
        "ingest service up",
        identity_project=settings.identity_project_id,
        graph_topic=settings.ingested_topic_path,
        reader_sa=settings.reader_sa_email,
        scope=settings.gmail_scope,
        bodies_included=settings.include_bodies,
        calendar_topic=settings.calendar_topic_path if settings.calendar_enabled else None,
    )
    if settings.include_bodies:
        # Loud on purpose. This is the highest-consequence setting in the
        # system, and it should be obvious from the first log line of any
        # deployment which posture is running.
        log.warning(
            "BODY ACCESS ENABLED: message content is being read and published",
            scope=settings.gmail_scope,
            max_body_chars=settings.max_body_chars,
            strip_quoted_replies=settings.strip_quoted_replies,
            note="staff notice and DPIA must reflect this",
        )
    try:
        yield
    finally:
        await deps.http.aclose()
        await deps.state.close()
        if deps.calendar_store is not None:
            await deps.calendar_store.close()
        if deps.embedder is not None:
            await deps.embedder.close()


app = FastAPI(title="google-reader", lifespan=lifespan, docs_url=None, redoc_url=None)


# -- caller identity (defence in depth) -----------------------------------


def verify_caller(request: Request) -> str:
    """Read the caller's identity from the OIDC token Cloud Run already verified.

    Cloud Run rejects unauthenticated requests before they reach this process,
    so the signature is checked upstream. This only reads the email claim so an
    unexpected-but-authorised caller is visible in the logs.
    """
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        # Local runs and health probes have no token.
        return "anonymous"
    token = header.split(" ", 1)[1]
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64))
        return claims.get("email") or claims.get("sub") or "unknown"
    except (IndexError, ValueError, binascii.Error, json.JSONDecodeError):
        return "unparsable"


# -- health ----------------------------------------------------------------


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict:
    # Proves the keyless impersonation chain works end to end, which is the
    # single most likely thing to be misconfigured on a fresh deploy.
    try:
        await deps.impersonator.token_for(
            deps.settings.directory_admin_email,
            ["https://www.googleapis.com/auth/admin.directory.user.readonly"],
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"impersonation chain not working: {exc}",
        ) from exc
    return {"status": "ready", "impersonation": "ok"}


# -- Gmail push ------------------------------------------------------------


@app.post("/push", status_code=204)
async def push(request: Request, caller: str = Depends(verify_caller)) -> Response:
    """Handle one Gmail change notification.

    The payload carries only {emailAddress, historyId} — never the message. It
    is a "something changed, go look" ping, so the work is history.list.

    On failure this returns 5xx so Pub/Sub redelivers. That is safe because the
    checkpoint only advances after a successful publish, so a redelivery either
    re-does work already done (the enricher is idempotent) or closes the gap.
    """
    envelope = await request.json()
    message = (envelope or {}).get("message") or {}
    raw = message.get("data")
    if not raw:
        log.warning("push with no data", caller=caller)
        return Response(status_code=204)

    try:
        payload = json.loads(base64.b64decode(raw))
    except (ValueError, binascii.Error):
        # Malformed and unfixable — ack it rather than loop forever.
        log.error("undecodable push payload", caller=caller)
        return Response(status_code=204)

    email = (payload.get("emailAddress") or "").lower()
    if not email:
        return Response(status_code=204)

    metrics.emit(metrics.PUSH_RECEIVED, mailbox=email)
    await deps.state.touch_notification(email)

    result = await deps.ingestor.sync_mailbox(email)
    log.info("push handled", mailbox=email, result=str(result))
    return Response(status_code=204)


# -- cron ------------------------------------------------------------------


@app.post("/cron/watch-renew")
async def cron_watch_renew(caller: str = Depends(verify_caller)) -> dict:
    log.info("watch renewal triggered", caller=caller)
    return await watch.renew_due(deps.gmail, deps.state, deps.settings)


@app.post("/cron/freshness-check")
async def cron_freshness(caller: str = Depends(verify_caller)) -> dict:
    log.info("freshness check triggered", caller=caller)
    return await watch.check_freshness(deps.state, deps.settings)


@app.post("/cron/calendar-sync")
async def cron_calendar_sync(caller: str = Depends(verify_caller)) -> dict:
    """Every in-scope calendar: incremental changes, then "starting soon"."""
    if deps.calendar is None:
        return {"enabled": False}
    log.info("calendar sync triggered", caller=caller)
    return await deps.calendar.run()


@app.post("/cron/directory-sync")
async def cron_directory_sync(caller: str = Depends(verify_caller)) -> dict:
    log.info("directory sync triggered", caller=caller)
    summary = await deps.directory.sync()

    # Newly discovered mailboxes need a watch and a first load.
    sem = asyncio.Semaphore(deps.settings.mailbox_concurrency)

    async def onboard(email: str) -> None:
        async with sem:
            ok = await watch.register(
                deps.gmail, deps.state, email, deps.settings.gmail_push_topic
            )
            if ok:
                await deps.ingestor.initial_backfill(email)

    if summary.get("new_mailboxes"):
        await asyncio.gather(*(onboard(e) for e in summary["new_mailboxes"]))

    # Stop Gmail pushing for mailboxes that just left scope. Without this the
    # watch stays live for up to 7 days; we would refuse to read the
    # notifications, but not receiving them at all is the stronger position.
    async def unwatch(email: str) -> None:
        async with sem:
            try:
                await deps.gmail.stop_watch(email)
                log.info("stopped watch for out-of-scope mailbox", mailbox=email)
            except Exception as exc:  # noqa: BLE001
                # Not fatal: renew_due already skips it, so the watch lapses
                # within ~7 days regardless.
                log.warning("could not stop watch", mailbox=email, error=str(exc))

    if summary.get("newly_excluded"):
        await asyncio.gather(*(unwatch(e) for e in summary["newly_excluded"]))

    return summary


@app.post("/cron/reconcile-sweep")
async def cron_reconcile_sweep(caller: str = Depends(verify_caller)) -> dict:
    """Run a delta for every active mailbox.

    Its real job is not finding missed mail — it is advancing every checkpoint,
    including on mailboxes with no traffic. A quiet mailbox whose checkpoint is
    never touched is exactly the one that ages out of Gmail's change-log window.
    """
    log.info("reconcile sweep triggered", caller=caller)
    mailboxes = await deps.state.active_mailboxes()
    sem = asyncio.Semaphore(deps.settings.mailbox_concurrency)

    async def one(email: str):
        async with sem:
            try:
                return await deps.ingestor.sync_mailbox(email)
            except Exception as exc:  # noqa: BLE001
                log.error("sweep failed for mailbox", mailbox=email, error=str(exc))
                metrics.emit(metrics.SYNC_FAILED, mailbox=email, phase="sweep")
                return None

    results = await asyncio.gather(*(one(m.email) for m in mailboxes))
    ok = [r for r in results if r is not None]
    return {
        "mailboxes": len(mailboxes),
        "succeeded": len(ok),
        "failed": len(results) - len(ok),
        "ingested": sum(r.ingested for r in ok),
        "resynced": sum(1 for r in ok if r.resynced),
    }


# -- manual ----------------------------------------------------------------


class BackfillRequest(BaseModel):
    mailbox: str
    force_full: bool = False


@app.post("/admin/backfill")
async def admin_backfill(
    body: BackfillRequest, caller: str = Depends(verify_caller)
) -> dict:
    log.info("manual backfill", mailbox=body.mailbox, caller=caller, full=body.force_full)
    await watch.register(
        deps.gmail, deps.state, body.mailbox, deps.settings.gmail_push_topic
    )
    if body.force_full:
        result = await deps.ingestor.reconcile(body.mailbox, full=True)
    else:
        result = await deps.ingestor.sync_mailbox(body.mailbox)
    return {"result": str(result), "ingested": result.ingested}
