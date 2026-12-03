"""HTTP surface.

    POST /github/events   the GitHub App's webhook. Public, signature-verified.
    GET  /livez  /readyz

One delivery: check its size, its HMAC and its account; add who its people are and,
for a completed workflow run, how the runs before it ended; publish it to
`github-ingested`; answer. GitHub waits 10 seconds for an answer and marks a
delivery failed after that, so nothing here waits longer than the CI lookup's
4-second budget and a publish. A failed delivery can be redelivered from the App's
settings for three days.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime

import httpx
import structlog
from fastapi import FastAPI, HTTPException, Request, Response

from . import ci, record, secrets, signature
from .config import Settings, get_settings
from .github import GitHubApp
from .people import Directory
from .publisher import Publisher, TooLarge

log = structlog.get_logger(__name__)

# The budget for the one API call a delivery may make (CI context), inside GitHub's 10 s.
CI_LOOKUP_SECONDS = 4.0


def _configure_logging(level: str) -> None:
    logging.basicConfig(level=level.upper(), format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[level.upper()]
        ),
    )


class Deps:
    settings: Settings
    webhook_secret: str
    publisher: Publisher
    directory: Directory
    # None when the App's key isn't configured: deliveries still go, without people or CI.
    github: GitHubApp | None = None


deps = Deps()


async def _refresh_members() -> None:
    """Re-read the member directory forever. A failed read keeps the last one."""
    while True:
        try:
            deps.directory.load(await deps.github.members())
            log.info("member directory read", members=deps.directory.size)
        except Exception as exc:  # noqa: BLE001
            log.error("member directory read failed", error=str(exc)[:200])
        await asyncio.sleep(deps.settings.members_refresh_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    _configure_logging(s.log_level)
    deps.settings = s
    deps.webhook_secret = await secrets.resolve(
        s.webhook_secret, s.webhook_secret_name, "github webhook secret")
    deps.publisher = Publisher(s.events_topic_path, s.gzip_over_bytes)
    deps.directory = Directory(s.domains, s.fixed_emails)
    http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0))
    refresh = None
    if s.app_id and (s.private_key or s.private_key_name):
        key = await secrets.resolve(s.private_key, s.private_key_name, "github app private key")
        deps.github = GitHubApp(s.app_id, key, s.expected_account, s.api_url, http)
        refresh = asyncio.create_task(_refresh_members())
    else:
        # Loud: every person would reach Mind as a bare login, and no CI failure
        # would know its episode.
        log.warning("no GitHub App configured: deliveries go without people or CI context")
    log.info("github reader up", topic=s.events_topic_path, account=s.expected_account,
             app=bool(deps.github))
    try:
        yield
    finally:
        if refresh:
            refresh.cancel()
            with suppress(asyncio.CancelledError):
                await refresh
        await http.aclose()


app = FastAPI(title="github-reader", lifespan=lifespan, docs_url=None, redoc_url=None)


# NOT /healthz: Cloud Run reserves that path (measured).
@app.get("/livez")
async def livez() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict:
    return {"status": "ready", "app": deps.github is not None, "members": deps.directory.size}


async def _ci_context(payload: dict) -> dict | None:
    """How the runs before this one ended, or None when that can't be read in time."""
    run = payload.get("workflow_run") or {}
    repo = (payload.get("repository") or {}).get("full_name")
    if not deps.github or not repo or not run.get("workflow_id") or not run.get("head_branch"):
        return None
    attempt = run.get("run_attempt") or 1

    async def lookups():
        # A re-run keeps its run number, and the runs list holds only its latest attempt, so
        # the attempt before it is read on its own.
        return await asyncio.gather(
            deps.github.completed_runs(repo, run["workflow_id"], run["head_branch"]),
            deps.github.attempt_conclusion(repo, run["id"], attempt - 1)
            if attempt > 1 else asyncio.sleep(0))

    try:
        earlier, before = await asyncio.wait_for(lookups(), CI_LOOKUP_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.warning("ci context unavailable", repo=repo, run=run.get("id"),
                    error=type(exc).__name__)
        return None
    return ci.context(run, earlier, before)


@app.post("/github/events")
async def github_events(request: Request) -> Response:
    limit = deps.settings.max_body_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        log.warning("rejected oversized body", content_length=declared)
        raise HTTPException(status_code=413, detail="payload too large")
    raw = await request.body()
    if len(raw) > limit:
        log.warning("rejected oversized body after read", size=len(raw))
        raise HTTPException(status_code=413, detail="payload too large")

    try:
        signature.verify(deps.webhook_secret, request.headers.get(signature.HEADER), raw)
    except signature.SignatureError as exc:
        log.warning("rejected unsigned request", reason=str(exc))
        raise HTTPException(status_code=401, detail="invalid signature") from exc

    event = request.headers.get("X-GitHub-Event") or ""
    delivery = request.headers.get("X-GitHub-Delivery") or ""
    try:
        payload = json.loads(raw)
    except ValueError:
        log.warning("signed request with unparsable body", delivery=delivery)
        return Response(status_code=400)
    if not isinstance(payload, dict):
        return Response(status_code=400)
    if event == "ping":
        # Sent once when the webhook is set up: nothing happened.
        log.info("ping", delivery=delivery, zen=payload.get("zen"))
        return Response(status_code=204)

    accounts = record.accounts_of(payload)
    if not accounts:
        log.info("delivery about no account, not published", github_event=event,
                 delivery=delivery)
        return Response(status_code=204)
    # Every account it names must be ours: the installation's as well as the repository's.
    expected = deps.settings.expected_account.lower()
    if accounts != {expected}:
        log.warning("rejected delivery for another account", accounts=sorted(accounts),
                    github_event=event)
        raise HTTPException(status_code=403, detail="unexpected account")

    action = payload.get("action") or ""
    context = (await _ci_context(payload)
               if event == "workflow_run" and action == "completed" else None)
    data = record.build(
        delivery=delivery, event=event, received_at=datetime.now(UTC).isoformat(),
        host=deps.settings.github_host,
        people=deps.directory.lookup(record.logins_in(payload)), ci=context, raw_payload=raw)
    repo = (payload.get("repository") or {}).get("full_name") or ""
    try:
        await deps.publisher.publish(data, event=event, action=action, delivery=delivery,
                                     repo=repo)
    except TooLarge as exc:
        # Redelivering it would fail the same way; say so and let it go.
        log.error("delivery too large to publish", github_event=event, delivery=delivery, repo=repo,
                  size=str(exc))
        return Response(status_code=204)
    except Exception as exc:  # noqa: BLE001
        log.error("publish failed", github_event=event, delivery=delivery, error=str(exc)[:200])
        raise HTTPException(status_code=503, detail="publish failed") from exc
    log.info("delivery published", github_event=event, action=action, delivery=delivery, repo=repo)
    return Response(status_code=204)
