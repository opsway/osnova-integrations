"""Publishes normalized records to the graph project's Pub/Sub topic.

This is the only egress from the ingest side, and it is a one-way door: the
ingest service account holds roles/pubsub.publisher on exactly one topic in
the graph project and nothing else there. It cannot read the topic back, and
it cannot touch the graph store.

The enricher on the other side must be idempotent on (mailbox, gmail_id).
Pub/Sub is at-least-once, and the recovery paths here deliberately re-publish
overlapping ranges rather than risk a gap — duplicates are by design.

Two *different* kinds of duplicate arrive here, and only one of them is
redelivery:

  * same (mailbox, gmail_id) twice   — at-least-once / overlapping reconcile.
    Collapse on that key.
  * same rfc822_message_id, different mailbox — one email observed in several
    monitored mailboxes. Not a duplicate to discard: each copy carries its own
    labels and its own route back to the source. Collapse to one Email node,
    keep every Observation.

One message per record. A record is never a thread — the queue carries no
sibling messages, and the enricher assembles a thread from the References /
In-Reply-To chain across records.
"""

from __future__ import annotations

import asyncio
import gzip
import json

import structlog
from google.cloud import pubsub_v1

from . import metrics
from .models import CalendarRecord, MessageRecord

log = structlog.get_logger(__name__)

# Pub/Sub rejects any message over 10 MiB. Bodies make that reachable, so the
# ceiling here is deliberately well below it: a record that large is a bug or a
# pathological thread, and either way shedding content beats losing the record.
MAX_PUBLISH_BYTES = 8 * 1024 * 1024

# gzip level 6 is the knee of the curve on email prose — roughly 3.5-4x, and
# level 9 buys a couple of percent for materially more CPU on the hot path.
GZIP_LEVEL = 6


class Publisher:
    def __init__(self, topic_path: str, *, compress_above_bytes: int = 16_384) -> None:
        self._topic = topic_path
        # Pub/Sub's data field is bytes, so gzip costs no base64
        # padding here — compressing a field *inside* the JSON would give back
        # a third of the win. Small records stay plain so they remain readable
        # in the console, which is worth more than the few bytes saved.
        self._compress_above = compress_above_bytes
        # Batch aggressively: backfill publishes in large bursts and the
        # per-message overhead otherwise dominates.
        self._client = pubsub_v1.PublisherClient(
            batch_settings=pubsub_v1.types.BatchSettings(
                max_messages=500,
                max_bytes=5 * 1024 * 1024,
                max_latency=0.5,
            )
        )

    def _encode(self, record: MessageRecord | CalendarRecord) -> tuple[bytes, str | None]:
        """Serialize, compressing above the threshold. Returns (data, encoding)."""
        raw = record.model_dump_json().encode("utf-8")
        if len(raw) <= self._compress_above:
            return raw, None
        return gzip.compress(raw, compresslevel=GZIP_LEVEL), "gzip"

    async def publish_messages(self, records: list[MessageRecord]) -> int:
        items: list[tuple[bytes, dict]] = []
        for r in records:
            payload = r
            data, encoding = self._encode(payload)

            # Shed in order of what the analyst can least afford to lose.
            # Thread context goes first: it is reconstructible from the other
            # records in the thread, whereas this record's own body is the only
            # copy of its new content anywhere in the system. The previous
            # ordering dropped body_text first, which on a fat record threw
            # away the citation to save the context.
            if len(data) > MAX_PUBLISH_BYTES:
                log.warning(
                    "record over publish limit, dropping thread context",
                    mailbox=r.mailbox,
                    gmail_id=r.gmail_id,
                    bytes=len(data),
                    context_messages=len(payload.thread_context),
                )
                metrics.emit(
                    metrics.THREAD_CONTEXT_DROPPED,
                    mailbox=r.mailbox,
                    gmail_id=r.gmail_id,
                )
                payload = payload.model_copy(
                    update={"thread_context": [], "thread_context_truncated": True}
                )
                data, encoding = self._encode(payload)

            if len(data) > MAX_PUBLISH_BYTES:
                # Shed the body rather than lose the edge. The graph still gets
                # participants, threading and subject; the enricher sees
                # body_truncated and knows the content is incomplete.
                log.warning(
                    "record still over publish limit, dropping body",
                    mailbox=r.mailbox,
                    gmail_id=r.gmail_id,
                    bytes=len(data),
                )
                metrics.emit(
                    metrics.BODY_DROPPED, mailbox=r.mailbox, gmail_id=r.gmail_id
                )
                payload = payload.model_copy(
                    update={"body_text": None, "body_truncated": True}
                )
                data, encoding = self._encode(payload)

            attrs = {
                "type": "message.ingested",
                "mailbox": r.mailbox,
                "gmail_id": r.gmail_id,
                "thread_id": r.thread_id,
                # The cross-mailbox identity keys, on the envelope so a
                # consumer can dedupe without decompressing.
                "thread_key": payload.thread_key or "",
                "rfc822_message_id": payload.rfc822_message_id or "",
                "has_body": "true" if payload.body_text else "false",
                "thread_context_messages": str(len(payload.thread_context)),
            }
            if encoding:
                attrs["content_encoding"] = encoding
            items.append((data, attrs))
        return await self._publish(items)

    async def publish_calendar(self, records: list[CalendarRecord]) -> int:
        """Calendar changes. Same encoding, their own topic.

        The attributes carry the dedupe key so a consumer can collapse without
        decompressing, as message-ingested carries rfc822_message_id. Nothing
        that says what the meeting is about goes on the envelope.
        """
        items: list[tuple[bytes, dict]] = []
        for r in records:
            data, encoding = self._encode(r)
            attrs = {
                "type": "calendar.changed",
                "kind": r.kind,
                "mailbox": r.mailbox,
                "event_key": r.key_hash,
                "series_key": r.series_hash,
                "version": r.version,
            }
            if encoding:
                attrs["content_encoding"] = encoding
            items.append((data, attrs))
        return await self._publish(items)

    async def _publish(self, items: list[tuple[bytes, dict]]) -> int:
        if not items:
            return 0

        def _do() -> int:
            futures = [
                self._client.publish(self._topic, data=data, **attrs)
                for data, attrs in items
            ]
            # Resolve every future so a publish failure surfaces here and the
            # caller does not advance its checkpoint past unpublished work.
            for f in futures:
                f.result(timeout=60)
            return len(futures)

        # The Pub/Sub client is threaded and blocking; keep it off the loop.
        count = await asyncio.to_thread(_do)
        log.debug("published", count=count, topic=self._topic)
        return count

    async def publish_raw(self, payload: dict, attrs: dict) -> None:
        """Escape hatch for operational events (used by tests and probes)."""
        await self._publish([(json.dumps(payload).encode("utf-8"), attrs)])
