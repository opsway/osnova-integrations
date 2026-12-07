"""Pub/Sub publish of `orc-ingested` records. Topic-scoped, cross-project, one-way.

The topic lives in `example-topics` (a GCP project id kept after Mycelium was retired, repo
Beside the other readers' topics; this reader may publish there and do nothing else.
Futures are resolved before the run reports success, because fire-and-forget turns a broken topic
into a silent one.
"""

from __future__ import annotations

import json
from typing import Any, Protocol


class Sink(Protocol):
    def publish_record(self, record: dict[str, Any]) -> None: ...
    def flush(self) -> None: ...


class Publisher:
    def __init__(self, project_id: str, topic: str) -> None:
        from google.cloud import pubsub_v1

        self._client = pubsub_v1.PublisherClient()
        self._topic = self._client.topic_path(project_id, topic)
        self._pending: list = []
        self.sent = 0

    def publish_record(self, record: dict[str, Any]) -> None:
        """One record: JSON body; attributes carry identity and kind only."""
        self._pending.append(self._client.publish(
            self._topic,
            json.dumps(record, ensure_ascii=False).encode("utf-8"),
            source="orc",
            kind=str(record.get("kind") or ""),
            # The organization a report's record is about; a task event's room.
            uid=str(record.get("org_uid") or (record.get("room") or {}).get("uid") or ""),
        ))

    def flush(self) -> None:
        """Wait for every outstanding publish, and raise if any failed."""
        pending, self._pending = self._pending, []
        for future in pending:
            future.result()
        self.sent += len(pending)


class MemorySink:
    """For tests and dry runs: what would have been published."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def publish_record(self, record: dict[str, Any]) -> None:
        self.records.append(record)

    def flush(self) -> None:
        pass
