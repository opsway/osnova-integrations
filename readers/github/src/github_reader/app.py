"""HTTP surface.

    POST /github/events   the GitHub App's webhook. Public, signature-verified.
    GET  /livez  /readyz

One delivery: check its size, its HMAC and its account; add who its people are and what
GitHub didn't say: for a completed workflow run, how the runs before it ended; for a push to
a feature branch, its pull requests; for a pull request opened, its commits (pulls.py);
publish it to `github-ingested`; answer. GitHub waits 10 seconds for an answer and marks a
delivery failed after that, so nothing here waits longer than one lookup's
4-second budget and a publish. A failed delivery can be redelivered from the App's
settings for three days.

A push that creates a feature branch is the exception: it is answered at once (202) and
published `PUSH_HOLD_SECONDS` later, with the pull requests its branch has by then.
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

from . import ci, pulls, record, secrets, signature
from .config import Settings, get_settings
from .github import GitHubApp
from .people import Directory
from .publisher import Publisher, TooLarge

log = structlog.get_logger(__name__)

# The budget for the one API call a delivery may make (CI context, a branch's pull requests,
# a pull request's commits), inside GitHub's 10 s.
LOOKUP_SECONDS = 4.0
# What a shutdown may spend publishing held pushes, inside Cloud Run's 10 s after SIGTERM.
FLUSH_SECONDS = 8.0
# A held push's publish is tried this many times: GitHub already has its answer, so nothing
# else would try again.
HELD_PUBLISH_TRIES = 3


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
    # None when the App's key isn't configured: deliveries still go, without people, CI, pull
    # requests or commits, and nothing is held.
    github: GitHubApp | None = None
    holds: pulls.Holds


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
    deps.holds = pulls.Holds(s.push_hold_seconds, s.held_max)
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
        # Held pushes go now, before the client they look up with closes.
        if len(deps.holds):
            log.info("publishing held pushes before stopping", held=len(deps.holds))
        await deps.holds.flush(FLUSH_SECONDS)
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
        earlier, before = await asyncio.wait_for(lookups(), LOOKUP_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.warning("ci context unavailable", repo=repo, run=run.get("id"),
                    error=type(exc).__name__)
        return None
    return ci.context(run, earlier, before)


async def _pulls_context(payload: dict, branch: str) -> list[dict] | None:
    """The pull requests whose head is `branch`, newest first, or None when they can't be
    read in time."""
    repo = payload.get("repository") or {}
    owner = (repo.get("owner") or {}).get("login")
    if not deps.github or not repo.get("full_name") or not owner:
        return None
    try:
        found = await asyncio.wait_for(
            deps.github.branch_pulls(repo["full_name"], owner, branch), LOOKUP_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.warning("branch pulls unavailable", repo=repo.get("full_name"),
                    error=type(exc).__name__)
        return None
    return [pulls.pull_summary(p) for p in found if isinstance(p, dict)]


async def _commits_context(payload: dict) -> list[dict] | None:
    """A pull request's commits, or None when they can't be read in time."""
    repo = (payload.get("repository") or {}).get("full_name")
    number = (payload.get("pull_request") or {}).get("number")
    if not deps.github or not repo or not number:
        return None
    try:
        found = await asyncio.wait_for(deps.github.pull_commits(repo, number), LOOKUP_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.warning("pull commits unavailable", repo=repo, pull=number,
                    error=type(exc).__name__)
        return None
    return [pulls.commit_summary(c) for c in found if isinstance(c, dict)]


async def _publish(data: bytes, event: str, action: str, delivery: str, repo: str) -> None:
    await deps.publisher.publish(data, event=event, action=action, delivery=delivery, repo=repo)


def _held_release(payload: dict, raw: bytes, delivery: str, received_at: str, branch: str):
    """What publishes a held push when its hold is over."""
    repo = (payload.get("repository") or {}).get("full_name") or ""

    async def release() -> None:
        found = await _pulls_context(payload, branch)
        data = record.build(
            delivery=delivery, event="push", received_at=received_at,
            host=deps.settings.github_host,
            people=deps.directory.lookup(record.logins_in(payload)), ci=None,
            pulls=found, held_seconds=deps.holds.seconds, raw_payload=raw)
        for attempt in range(1, HELD_PUBLISH_TRIES + 1):
            try:
                await _publish(data, "push", "", delivery, repo)
            except TooLarge as exc:
                log.error("held push too large to publish", delivery=delivery, repo=repo,
                          size=str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("held push publish failed", delivery=delivery, attempt=attempt,
                            error=str(exc)[:200])
                if attempt < HELD_PUBLISH_TRIES:
                    await asyncio.sleep(1)
                continue
            log.info("held push published", delivery=delivery, repo=repo,
                     pulls=None if found is None else len(found))
            return
        # GitHub had its answer: only a redelivery from the App's Advanced page brings it back.
        log.error("held push lost: redeliver it from the App's Advanced page",
                  delivery=delivery, repo=repo)

    return release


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
    received_at = datetime.now(UTC).isoformat()
    repo = (payload.get("repository") or {}).get("full_name") or ""
    context = (await _ci_context(payload)
               if event == "workflow_run" and action == "completed" else None)
    extra: dict = {}
    logins = record.logins_in(payload)
    branch = (pulls.feature_branch(payload, deps.settings.excepted_branches)
              if event == "push" else None)
    if branch and pulls.creates_branch(payload) and deps.github:
        # A new branch: its pull request usually follows within seconds (pulls.py).
        if deps.holds.hold(_held_release(payload, raw, delivery, received_at, branch)):
            log.info("push held", delivery=delivery, repo=repo, seconds=deps.holds.seconds)
            return Response(status_code=202)
        log.warning("hold full: push published at once", delivery=delivery, held=len(deps.holds))
    if branch:
        extra["pulls"] = await _pulls_context(payload, branch)
    elif event == "pull_request" and action == "opened":
        extra["commits"] = await _commits_context(payload)
        logins |= record.logins_in(extra["commits"] or [])
    data = record.build(
        delivery=delivery, event=event, received_at=received_at,
        host=deps.settings.github_host,
        people=deps.directory.lookup(logins), ci=context, raw_payload=raw, **extra)
    try:
        await _publish(data, event, action, delivery, repo)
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
