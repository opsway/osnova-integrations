"""Assembling the prior messages of a thread into record context.

Why this exists: a claim is often unreadable on its own. "Yes, I confirm" is
the whole payload of a message that settles a negotiation, and nothing about it
can be extracted without the question it answers. The graph holds no message
bodies, so the context cannot be reconstructed downstream — it has to travel
with the record.

Two properties this module is responsible for:

1. **Prior messages only.** Context is everything in the thread *older* than
   the record it hangs off. A record is a point-in-time statement — "here is a
   message, and here is what had been said before it" — which keeps the meaning
   stable no matter when it is reprocessed, and keeps the volume bounded to
   what a reply actually needs.

2. **Newest-first truncation.** When the budget runs out, the *oldest* messages
   are dropped, because the antecedent of "Yes, I confirm" is almost always the
   message immediately before it. Dropping the newest would throw away the only
   part that reliably matters.

Quoted-reply stripping is what makes this cheap enough to do at all:
each message contributes only its own new text, so a thread of N messages costs
O(N) characters rather than O(N**2). Assembling context from stripped siblings
yields every sentence exactly once — which a fat quoted body cannot do.
"""

from __future__ import annotations

import structlog

from . import bodies
from .models import MessageRecord, Party, ThreadMessage

log = structlog.get_logger(__name__)


def _internal_date_ms(raw: dict) -> int:
    try:
        return int(raw.get("internalDate") or 0)
    except (TypeError, ValueError):
        return 0


def build_context(
    thread: dict,
    *,
    current_gmail_id: str,
    domain: str,
    max_total_chars: int,
    max_message_chars: int,
    strip_quotes: bool = True,
) -> tuple[list[ThreadMessage], bool]:
    """Return (prior messages oldest-first, truncated).

    `thread` is a threads.get response. The current message is excluded: it is
    already the record's own body, and carrying it twice would have the analyst
    counting one claim as two.
    """
    messages = thread.get("messages") or []

    current_ms: int | None = None
    for raw in messages:
        if raw.get("id") == current_gmail_id:
            current_ms = _internal_date_ms(raw)
            break

    prior: list[dict] = []
    for raw in messages:
        if raw.get("id") == current_gmail_id:
            continue
        # Strictly older. When the current message is missing from the thread
        # (it can be, on a reconcile of something since moved) fall back to
        # taking everything, since there is no pivot to compare against.
        if current_ms is not None and _internal_date_ms(raw) >= current_ms:
            continue
        prior.append(raw)

    prior.sort(key=_internal_date_ms)

    # Walk newest-first so the budget is spent on the messages nearest the
    # claim, then restore chronological order for the reader.
    picked: list[ThreadMessage] = []
    spent = 0
    truncated = False
    for raw in reversed(prior):
        extracted = bodies.extract(
            raw.get("payload") or {},
            max_chars=max_message_chars,
            strip_quotes=strip_quotes,
        )
        text = extracted.text or ""
        if spent + len(text) > max_total_chars:
            truncated = True
            break
        spent += len(text)

        headers = {
            (h.get("name") or "").lower(): (h.get("value") or "")
            for h in (raw.get("payload") or {}).get("headers") or []
        }
        senders = MessageRecord._parties(headers.get("from"), domain)
        picked.append(
            ThreadMessage(
                rfc822_message_id=(headers.get("message-id") or "").strip().strip("<>")
                or None,
                sent_at=MessageRecord._sent_at(raw),
                sender=senders[0] if senders else None,
                subject=headers.get("subject") or None,
                body_text=text or None,
                body_truncated=extracted.truncated,
            )
        )

    picked.reverse()
    return picked, truncated


__all__ = ["build_context", "Party"]
