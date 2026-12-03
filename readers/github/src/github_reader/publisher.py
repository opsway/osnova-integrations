"""Publishes records to `github-ingested`.

Runs inside GitHub's 10-second delivery budget, so a publish is resolved before the
handler answers: a failure surfaces as a 503, GitHub marks the delivery failed, and
it can be redelivered, instead of being acknowledged and lost.
"""

from __future__ import annotations

import asyncio
import gzip

from google.cloud import pubsub_v1

# Pub/Sub refuses a message over 10 MB; a record this large after gzip can't go.
MAX_MESSAGE_BYTES = 9_500_000


class TooLarge(Exception):
    pass


class Publisher:
    def __init__(self, topic_path: str, gzip_over: int) -> None:
        self._topic = topic_path
        self._gzip_over = gzip_over
        self._client = pubsub_v1.PublisherClient(
            batch_settings=pubsub_v1.types.BatchSettings(
                max_messages=100, max_bytes=1024 * 1024, max_latency=0.05)
        )

    async def publish(self, data: bytes, **attributes: str) -> None:
        if len(data) > self._gzip_over:
            data = gzip.compress(data)
            attributes["content_encoding"] = "gzip"
        if len(data) > MAX_MESSAGE_BYTES:
            raise TooLarge(f"{len(data)} bytes after gzip")

        def _do() -> None:
            self._client.publish(self._topic, data=data, **attributes).result(timeout=8)

        await asyncio.to_thread(_do)
