"""Where `orc-task-reader` stands in ORC's task events feed: one `orc_events.id`.

The only state in this package, and only the task job's: the reports the hourly job reads are
whole every time, while the feed is a stream read after a cursor.

**One small object in a bucket of the job's own project**, as sync/jira keeps its state
(`jira_sync/state.py`): read once and written at most once per run, with the generation it was
read at as a precondition, so two overlapping runs cannot both move it.

**Written only after the run's records are published.** A run that fails before that leaves the
cursor where it was, and the next run publishes the same rows again; their events' ids name the
turn, and Mind ignores an id it has seen.

**No cursor** (the first run, or the object lost) means "start at ORC's `head`": the turns that
ended before are never sent (the agents' fallback timers cover them), rather than up to 30 days
of turns replayed into Mind.

Holds the cursor and when it was written: no room, no person.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Protocol

import structlog

log = structlog.get_logger("orc_reader.cursor")

SCHEMA_VERSION = 1


class CursorConflict(RuntimeError):
    """Another run wrote the cursor after this one read it."""


class Cursor(Protocol):
    def load(self) -> int | None:
        """The `after` to read from, or None when there is none."""

    def save(self, after: int) -> None: ...


def encode(after: int, now: datetime | None = None) -> bytes:
    body = {"schema_version": SCHEMA_VERSION, "after": after,
            "saved_at": (now or datetime.now(UTC)).isoformat()}
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode()


def decode(blob: bytes) -> int:
    body = json.loads(blob)
    if body.get("schema_version") != SCHEMA_VERSION:
        # Refused rather than guessed at: a misread cursor replays or skips turns.
        raise ValueError(f"unknown cursor schema {body.get('schema_version')!r}")
    after = body.get("after")
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        raise ValueError(f"the cursor is not an event id: {after!r}")
    return after


class MemoryCursor:
    """For tests, and for a dry run with no bucket."""

    def __init__(self, after: int | None = None) -> None:
        self.after = after
        self.saves = 0

    def load(self) -> int | None:
        return self.after

    def save(self, after: int) -> None:
        # Through the codec, so a test exercises what production stores.
        self.after = decode(encode(after))
        self.saves += 1


class GcsCursor:
    """`gs://<bucket>/<object>`, read once and written at most once per run."""

    def __init__(self, bucket: str, name: str, project_id: str = "") -> None:
        from google.cloud import storage

        self._name = name
        self._bucket = storage.Client(project=project_id or None).bucket(bucket)
        self._generation: int = 0  # 0 = "must not exist yet" as a precondition

    def load(self) -> int | None:
        blob = self._bucket.get_blob(self._name)
        if blob is None:
            self._generation = 0
            return None
        self._generation = int(blob.generation)
        after = decode(blob.download_as_bytes(if_generation_match=self._generation))
        log.info("cursor loaded", after=after, generation=self._generation)
        return after

    def save(self, after: int) -> None:
        from google.api_core.exceptions import PreconditionFailed

        blob = self._bucket.blob(self._name)
        try:
            blob.upload_from_string(encode(after), content_type="application/json",
                                    if_generation_match=self._generation)
        except PreconditionFailed as exc:
            raise CursorConflict(
                "the cursor changed since this run read it — another execution overlapped; "
                "what this run published is published again by the next, and Mind ignores "
                "the repeats") from exc
        self._generation = int(blob.generation or 0)
        log.info("cursor saved", after=after, generation=self._generation)
