"""A push in the light of its branch's pull requests, and the hold on a new branch's push.

A push payload never says whether its branch has a pull request, and a pull request's payload
never lists its commits. The connector needs both (OSNOVA-90):

  - a push to a branch with an open pull request is that pull request's episode in Mind, so
    each later commit is the same memory presented again and wakes no one by itself;
  - a push that creates a branch is usually followed, seconds later, by its pull request
    (Claude Code pushes, then opens one). The push is held here `PUSH_HOLD_SECONDS` (120), then
    published with the branch's pull requests as they are by then; one opened in the meantime
    carries the push's commits in its own event, and the connector sends that one only.

Pushes to the default branch and to `HOLD_EXCEPT_BRANCHES` (main, stage, Live …) are neither
looked up nor held: they go as they always did. What is news stays the connector's call: this
module only adds what GitHub didn't say, and decides when to publish.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import structlog

log = structlog.get_logger(__name__)


def branch_of(payload: dict) -> str | None:
    """The branch a push is to, or None for a tag or a deleted branch."""
    ref = payload.get("ref") or ""
    if not ref.startswith("refs/heads/") or payload.get("deleted"):
        return None
    return ref.removeprefix("refs/heads/") or None


def feature_branch(payload: dict, excepted: frozenset[str]) -> str | None:
    """A push's branch when it is neither the default nor an excepted one (any case)."""
    branch = branch_of(payload)
    default = ((payload.get("repository") or {}).get("default_branch") or "").lower()
    if not branch or branch.lower() == default or branch.lower() in excepted:
        return None
    return branch


def creates_branch(payload: dict) -> bool:
    return bool(payload.get("created")) and branch_of(payload) is not None


def pull_summary(pr: dict) -> dict:
    """What the connector reads of a pull request found for a branch."""
    user = pr.get("user") or {}
    return {"number": pr.get("number"), "state": pr.get("state"), "draft": pr.get("draft"),
            "title": pr.get("title"), "html_url": pr.get("html_url"),
            "created_at": pr.get("created_at"), "merged_at": pr.get("merged_at"),
            "user": {"login": user.get("login"), "type": user.get("type")}}


def commit_summary(c: dict) -> dict:
    """A pull request's commit, in a push payload's shape, so the connector lists both alike."""
    author = (c.get("commit") or {}).get("author") or {}
    return {"id": c.get("sha"), "message": (c.get("commit") or {}).get("message"),
            "url": c.get("html_url"),
            "author": {"name": author.get("name"), "email": author.get("email"),
                       "username": (c.get("author") or {}).get("login")}}


class Holds:
    """Pushes waiting to be published, each as a task in this process.

    A release runs when its time is up, or at once when the process is told to stop (`flush`,
    from the lifespan's shutdown: Cloud Run gives ten seconds after SIGTERM), so a deploy or a
    scale-in publishes what it held instead of dropping it. A crash loses them: the log names
    each held delivery, which can be redelivered from the App's Advanced page (three days).
    """

    def __init__(self, seconds: float, limit: int) -> None:
        self.seconds = seconds
        self.limit = limit
        self._tasks: set[asyncio.Task] = set()
        self._now: asyncio.Event | None = None

    def __len__(self) -> int:
        return len(self._tasks)

    def hold(self, release: Callable[[], Awaitable[None]]) -> bool:
        """Run `release` after the hold. False when full: the caller publishes at once."""
        if self.seconds <= 0 or len(self._tasks) >= self.limit:
            return False
        if self._now is None:
            self._now = asyncio.Event()
        task = asyncio.create_task(self._run(release, self._now))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _run(self, release: Callable[[], Awaitable[None]], now: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(now.wait(), self.seconds)
        except TimeoutError:
            pass
        try:
            await release()
        except Exception as exc:  # noqa: BLE001
            log.error("held push release failed", error=str(exc)[:200])

    async def flush(self, within: float) -> None:
        """Release everything held now, and wait for it up to `within` seconds."""
        if self._now is not None:
            self._now.set()
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=within)
