"""Structured counters.

Emitted as JSON log lines so Cloud Logging can turn them into log-based
metrics without extra infrastructure. The names below are the ones the
alerting policy in deploy/50_schedulers.sh keys off.

Alert on RESYNC as a *rate*, never per event: a steady trickle is healthy
operation, a spike means something real broke.
"""

from __future__ import annotations

import structlog

log = structlog.get_logger("google_reader.metric")

MESSAGES_INGESTED = "messages_ingested"
# Listed, fetched, and deliberately not published. Counted rather than
# silent: a filter nobody can see the effect of is a filter nobody notices
# has started dropping the wrong thing.
MESSAGES_SKIPPED = "messages_skipped"
# A record exceeded the publish ceiling and its body was shed to save the edge.
BODY_DROPPED = "body_dropped"
# Same ceiling, but the thread context was shed first — it is reconstructible
# from sibling records, the body is not.
THREAD_CONTEXT_DROPPED = "thread_context_dropped"
RESYNC = "resync_total"
WATCH_RENEWED = "watch_renewed"
WATCH_FAILED = "watch_failed"
MAILBOX_UNAVAILABLE = "mailbox_unavailable"
PUSH_RECEIVED = "push_received"
SYNC_FAILED = "sync_failed"
STALE_MAILBOX = "stale_mailbox"
# Vertex refused or was unreachable, so the record published without vectors.
# Not a lost message — an unsearchable one. Alert on the rate: a sustained
# non-zero value means a growing hole in search that nothing else reports.
EMBED_FAILED = "embed_failed"
# The document exceeded the model's input limit and its oldest part was cut.
# Expected on long threads; the flag on the node makes the affected set a query.
EMBED_TRUNCATED = "embed_truncated"
# A thread fetch failed, so the record went out without context. Not a lost
# message — a less analysable one. Alert on the rate, not on single events.
THREAD_CONTEXT_FAILED = "thread_context_failed"
# The thread exceeded the character budget and its oldest messages were
# dropped. A steady rate here is the signal that a re-read path is now worth
# building — until it fires, it is not.
THREAD_CONTEXT_TRUNCATED = "thread_context_truncated"

# --- calendar ---
# Changes published to the calendar topic, once per meeting change.
CALENDAR_PUBLISHED = "calendar_published"
# Read and deliberately not published, by reason: private, outOfOffice,
# focusTime, workingLocation, past, unknown. Counted so a filter that starts
# dropping the wrong thing is visible.
CALENDAR_SKIPPED = "calendar_skipped"
# The syncToken was refused (410) and a full listing ran instead.
CALENDAR_RESYNC = "calendar_resync"
CALENDAR_REMINDERS = "calendar_reminders"
CALENDAR_SYNC_FAILED = "calendar_sync_failed"
CALENDAR_UNAVAILABLE = "calendar_unavailable"

# Heartbeat for the freshness check itself.
#
# STALE_MAILBOX is an absence-of-signal detector, which leaves an obvious hole:
# if the freshness check stops running, it emits zero stale events and the alert
# on it stays silent forever. Indistinguishable from "everything is fine".
# So the watchdog emits its own heartbeat, and a metric-absence alert watches
# that. Without this, a dead scheduler job looks exactly like a healthy fleet.
FRESHNESS_RAN = "freshness_ran"


def emit(metric: str, value: int = 1, **labels) -> None:
    log.info("metric", metric=metric, value=value, **labels)
