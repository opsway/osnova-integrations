"""One run of `orc-task-reader`: read ORC's task events feed after the cursor, publish every row,
move the cursor, exit.

Every minute (deploy/60_task_deploy.sh). Each run reads pages until one is short (its
`next_after` is then ORC's `head`), at most `pages` of them; the rest waits for the next run.

**Every row is published**, `creator: null`, creators outside OpsWay's domains and rooms opened
through other clients included: who is asked is the connector's to decide, and a reader that
filters loses rows where no later step can see they were there.

**The cursor moves only after the run's records are published** (cursor.py), so a failed run
publishes the same rows again next time; the connector names each event by its turn, and Mind
ignores an id it has seen.

**No cursor** starts at `head`: the first run publishes nothing and remembers where the feed
stands. **An expired cursor** (`410 cursor_expired`, below ORC's retention floor) is logged as a
gap and the run resumes from `head`, never from the floor, which would replay up to 30 days of
turns into Mind (ADR-126 decision 5).
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

import structlog

from .cursor import Cursor
from .orc import TASK_DEFAULT_LIMIT, CursorExpired, Orc
from .publisher import Sink
from .record import build_task_record

log = structlog.get_logger("orc_reader.tasks")

# Pages a run reads at most (`TASK_PAGES`): 10 of 100 is a thousand turns a minute.
DEFAULT_PAGES = 10
NO_CREATOR = "(no creator)"
NO_CLIENT = "(no client)"


def _domain(record: dict[str, Any]) -> str:
    address = (record.get("creator") or {}).get("email") or ""
    return address.rpartition("@")[2].lower() or NO_CREATOR


def _client(record: dict[str, Any]) -> str:
    origin = record.get("origin")
    return (origin.get("client_name") or origin["client_id"]) if origin else NO_CLIENT


def run_tasks(orc: Orc, sink: Sink, cursor: Cursor, instance: str,
              pages: int = DEFAULT_PAGES, limit: int = TASK_DEFAULT_LIMIT,
              now: datetime | None = None) -> dict[str, Any]:
    """The run's counts. Raises if ORC, the topic or the cursor failed; the cursor is then left
    where it was."""
    if pages < 1:
        raise ValueError(f"pages must be 1 or more, not {pages}")
    now = now or datetime.now(UTC)
    start = cursor.load()
    counts: dict[str, Any] = {"cursor_from": start, "cursor_to": start, "pages": 0, "read": 0,
                              "published": 0, "expired": False, "more": False}
    if start is None:
        _, head, _ = orc.task_events(None)
        cursor.save(head)
        log.warning("no cursor: starting at head", head=head,
                    hint="turns that ended before now are not sent")
        counts.update(cursor_to=head, started_at_head=True)
        return counts

    domains: Counter[str] = Counter()
    clients: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    after = start
    full = False
    for _ in range(pages):
        counts["pages"] += 1
        try:
            rows, next_after, head = orc.task_events(after, limit)
        except CursorExpired as gap:
            # The turns between the cursor and the floor are gone from ORC: nobody is asked
            # about them, and the agents' fallback timers are what catches them.
            log.error("cursor expired: turns lost", after=gap.after,
                      oldest_available_after=gap.oldest_available_after, head=gap.head,
                      hint="resuming from head")
            counts["expired"] = True
            after, full = gap.head, True
            continue
        for row in rows:
            record = build_task_record(row, instance, now)
            domains[_domain(record)] += 1
            clients[_client(record)] += 1
            outcomes[str(record["outcome"])] += 1
            # Outcomes only: ids, enums and the creator's domain, never an address or a name.
            log.info("task event", event_id=record["event_id"], outcome=record["outcome"],
                     trigger=record["trigger"], domain=_domain(record), client=_client(record))
            sink.publish_record(record)
            counts["published"] += 1
        sink.flush()
        counts["read"] += len(rows)
        after, full = next_after, len(rows) == limit
        if not full:
            break
    # Pages left for the next run: the last page read was full (or the cursor was reset).
    counts["more"] = full
    counts.update(cursor_to=after, by_domain=dict(domains), by_client=dict(clients),
                  by_outcome=dict(outcomes))
    if after != start:
        cursor.save(after)
    return counts
