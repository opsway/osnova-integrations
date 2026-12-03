"""What this sync last published, so a run can tell what changed.

Until Mycelium was retired the graph was this sync's memory: `mirror_digest`
returned every uid the `jira` lane held with its version, and the diff was the
source's projection against it. With the graph gone the sync keeps the same
digest itself, in the same shape, so `reconcile.compare` is unchanged:

    {uid: {"label": "Project" | "Issue" | "Comment", "version": str | None,
           "deleted": bool}}

**One object, not one document per record.** The lane holds tens of thousands of uids
and the job runs every 15 minutes; a document per uid would be millions of reads a
day to learn that nothing moved. One gzipped JSON object in a bucket of the
sync's own project is one read and at most one write per run.

**Written only after every publish is confirmed**, with the generation it was
read at as a precondition. A failed run leaves the state as it was, so the next
run finds the same differences and publishes them again; Mind keys a Jira event
by a digest of what it says, so a repeat is a no-op there. Two overlapping runs
cannot both win: the second write fails on the precondition and that run is
retried by the next schedule.

Holds uids, versions and labels only: no summary, no comment text, no person.
"""

from __future__ import annotations

import gzip
import json
from typing import Any, Protocol

import structlog

log = structlog.get_logger("jira_sync.state")

SCHEMA_VERSION = 1
LABELS = {"project": "Project", "issue": "Issue", "comment": "Comment"}


class StateConflict(RuntimeError):
    """Another run wrote the state after this one read it."""


class DigestState(Protocol):
    def load(self) -> dict[str, dict[str, Any]] | None:
        """The remembered digest, or None when nothing has ever been remembered."""

    def save(self, rows: dict[str, dict[str, Any]]) -> None: ...


def as_digest(rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The shape `mirror_digest` returned, which `reconcile.compare` reads."""
    return [{"uid": uid, "label": r.get("label", ""), "version": r.get("version"),
             "deleted": bool(r.get("deleted"))} for uid, r in rows.items()]


def encode(rows: dict[str, dict[str, Any]]) -> bytes:
    body = {"schema_version": SCHEMA_VERSION, "rows": rows}
    return gzip.compress(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())


def decode(blob: bytes) -> dict[str, dict[str, Any]]:
    body = json.loads(gzip.decompress(blob))
    if body.get("schema_version") != SCHEMA_VERSION:
        # Refused rather than guessed at: a misread state is a run that either
        # republishes the whole lane or announces nothing.
        raise ValueError(f"unknown state schema {body.get('schema_version')!r}")
    return dict(body.get("rows") or {})


class MemoryState:
    """For tests and for dry runs that must not write."""

    def __init__(self, rows: dict[str, dict[str, Any]] | None = None) -> None:
        self.rows = None if rows is None else {k: dict(v) for k, v in rows.items()}
        self.saves = 0

    def load(self) -> dict[str, dict[str, Any]] | None:
        return None if self.rows is None else {k: dict(v) for k, v in self.rows.items()}

    def save(self, rows: dict[str, dict[str, Any]]) -> None:
        # Through the codec, so a test exercises what production stores.
        self.rows = decode(encode(rows))
        self.saves += 1


class GcsState:
    """`gs://<bucket>/<object>`, read once and written once per run."""

    def __init__(self, bucket: str, name: str, project_id: str = "") -> None:
        from google.cloud import storage

        self._blob_name = name
        self._bucket = storage.Client(project=project_id or None).bucket(bucket)
        self._generation: int = 0  # 0 = "must not exist yet" as a precondition

    def load(self) -> dict[str, dict[str, Any]] | None:
        blob = self._bucket.get_blob(self._blob_name)
        if blob is None:
            self._generation = 0
            return None
        self._generation = int(blob.generation)
        rows = decode(blob.download_as_bytes(if_generation_match=self._generation))
        log.info("state loaded", rows=len(rows), generation=self._generation)
        return rows

    def save(self, rows: dict[str, dict[str, Any]]) -> None:
        from google.api_core.exceptions import PreconditionFailed

        blob = self._bucket.blob(self._blob_name)
        try:
            blob.upload_from_string(encode(rows), content_type="application/gzip",
                                    if_generation_match=self._generation)
        except PreconditionFailed as exc:
            raise StateConflict(
                "the state changed since this run read it — another execution "
                "overlapped; the next run diffs against whatever it wrote") from exc
        self._generation = int(blob.generation or 0)
        log.info("state saved", rows=len(rows), generation=self._generation)
