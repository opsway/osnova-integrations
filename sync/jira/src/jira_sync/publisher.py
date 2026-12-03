"""Pub/Sub publish. Topic-scoped, cross-project, one-way.

The topic lives in the graph project; this sync is granted publish on that one
topic and nothing else — the same one-way door as every other reader. It cannot
read back what it sent.

Publishing does not block per message, and at this volume that is the difference
between a run that finishes and one that does not. The Odoo sync resolves each
future as it goes, which is fine for its small corpus; a first Jira load is
much larger, and a serial round-trip each would take longer than the job's timeout
for work the client is designed to batch.

Futures are still resolved — in chunks, and again at the end — because a publish
that failed must surface. Fire-and-forget would turn a broken topic into a
silent success.
"""

from __future__ import annotations

import structlog
from google.cloud import pubsub_v1

from .models import Envelope

log = structlog.get_logger("jira_sync.publisher")

# Resolved this often, so a broken topic is noticed within a chunk rather than
# after the whole run, and outstanding futures stay bounded.
RESOLVE_EVERY = 1_000


class Publisher:
    def __init__(self, project_id: str, topic: str) -> None:
        self._client = pubsub_v1.PublisherClient()
        self._topic = self._client.topic_path(project_id, topic)
        self._pending: list = []
        self.sent = 0

    async def publish(self, envelope: Envelope) -> None:
        # Attributes stay small and filterable; the record travels in the body.
        self._pending.append(self._client.publish(
            self._topic,
            envelope.model_dump_json().encode("utf-8"),
            source=envelope.source,
            instance=envelope.instance,
            kind=envelope.kind,
            uid=envelope.uid,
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
