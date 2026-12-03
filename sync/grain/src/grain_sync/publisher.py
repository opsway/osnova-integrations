"""Pub/Sub publish of `grain-ingested` records. Topic-scoped, cross-project, one-way.

The topic lives in `example-topics` (a GCP project id kept after Mycelium was retired, repo
This sync is granted publish on that one topic and nothing else. It cannot read back
what it sent. The record carries Grain's summary and action items, never a transcript
The transcript-bearing `grain-changed` stream is gone with the graph.

Futures are resolved in chunks and at the end, because fire-and-forget turns a broken topic
into a silent success.
"""

from __future__ import annotations

import json

import structlog
from google.cloud import pubsub_v1

log = structlog.get_logger("grain_sync.publisher")

# Resolved this often, so a broken topic is noticed within a chunk rather than
# after the whole run, and outstanding futures stay bounded.
RESOLVE_EVERY = 1_000


class Publisher:
    def __init__(self, project_id: str, topic: str) -> None:
        self._client = pubsub_v1.PublisherClient()
        self._topic = self._client.topic_path(project_id, topic)
        self._pending: list = []
        self.sent = 0

    def publish_record(self, record: dict) -> None:
        """One `grain-ingested` record (`stream.build_record`): JSON body, small attributes.

        The body carries Grain's summary and action items, never a transcript; the attributes
        carry identity and kind only, so nothing about the meeting is readable from them.
        """
        self._pending.append(self._client.publish(
            self._topic,
            json.dumps(record, ensure_ascii=False).encode("utf-8"),
            source="grain",
            kind=str(record.get("kind") or ""),
            uid=str(record.get("uid") or ""),
        ))
        if len(self._pending) >= RESOLVE_EVERY:
            self.flush()

    def flush(self) -> None:
        """Wait for every outstanding publish, and raise if any failed."""
        pending, self._pending = self._pending, []
        for future in pending:
            future.result()
        self.sent += len(pending)
        if pending:
            log.debug("published", chunk=len(pending), total=self.sent)
