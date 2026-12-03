"""Gmail watch registration and renewal.

A watch subscribes exactly one mailbox and expires within about seven days.
When it lapses, Gmail stops publishing for that mailbox and reports nothing:
no error, no callback, no failed request anywhere. The service stays green
while the mailbox quietly stops flowing.

Two defences, and you need both:

  renew_due()       renews anything expiring inside the window, daily.
                    Renewal is idempotent, so this simply runs every day.
  check_freshness() the actual safety net. Looks for active mailboxes that
                    have received no push recently. Absence of signal is the
                    only observable symptom of a lapsed watch, so monitoring
                    that only asks "are we erroring?" will never catch it.
"""

from __future__ import annotations

import asyncio

import structlog

from . import metrics
from .config import Settings
from .gmail import GmailClient, MailboxUnavailableError
from .state import StateStore

log = structlog.get_logger(__name__)


async def register(
    gmail: GmailClient, state: StateStore, email: str, topic: str
) -> bool:
    try:
        resp = await gmail.watch(email, topic)
    except MailboxUnavailableError as exc:
        log.warning("cannot watch mailbox", mailbox=email, detail=exc.body[:200])
        metrics.emit(metrics.WATCH_FAILED, mailbox=email, reason="unavailable")
        await state.mark_status(email, "unavailable")
        return False
    except Exception as exc:  # noqa: BLE001
        # The classic cause: the Pub/Sub topic has not granted
        # roles/pubsub.publisher to gmail-api-push@system.gserviceaccount.com.
        # The error does not point at the topic, so say it here.
        log.error(
            "watch registration failed",
            mailbox=email,
            error=str(exc),
            hint=(
                "check that the topic grants roles/pubsub.publisher to "
                "gmail-api-push@system.gserviceaccount.com"
            ),
        )
        metrics.emit(metrics.WATCH_FAILED, mailbox=email, reason="error")
        return False

    expiration = int(resp.get("expiration") or 0)
    await state.save_watch(email, expiration, resp.get("historyId"))
    metrics.emit(metrics.WATCH_RENEWED, mailbox=email)
    return True


async def renew_due(
    gmail: GmailClient, state: StateStore, settings: Settings
) -> dict[str, int]:
    """Renew every watch expiring inside the window. Safe to run daily."""
    mailboxes = await state.active_mailboxes()
    due = [
        m
        for m in mailboxes
        if m.watch_expires_within(settings.watch_renew_within_days)
        and not settings.is_out_of_scope(m.email, m.org_unit_path)
    ]

    sem = asyncio.Semaphore(settings.mailbox_concurrency)

    async def one(email: str) -> bool:
        async with sem:
            return await register(gmail, state, email, settings.gmail_push_topic)

    results = await asyncio.gather(*(one(m.email) for m in due))
    summary = {
        "considered": len(mailboxes),
        "due": len(due),
        "renewed": sum(1 for r in results if r),
        "failed": sum(1 for r in results if not r),
    }
    log.info("watch renewal sweep", **summary)
    return summary


async def check_freshness(state: StateStore, settings: Settings) -> dict:
    """Flag mailboxes that have gone quiet.

    Emits one metric per stale mailbox plus a total. Alert on the total, and
    on it crossing a threshold rather than on any single mailbox — a brand-new
    or genuinely idle mailbox will show up here legitimately.
    """
    # Heartbeat first, and unconditionally: this must be emitted even if the
    # checks below throw, because its absence is what tells us the watchdog
    # itself has died.
    metrics.emit(metrics.FRESHNESS_RAN)

    stale = await state.stale_mailboxes(settings.stale_after_hours)
    for m in stale:
        metrics.emit(
            metrics.STALE_MAILBOX,
            mailbox=m.email,
            last_notification=(
                m.last_notification_at.isoformat() if m.last_notification_at else None
            ),
            watch_expiry=m.watch_expiry.isoformat() if m.watch_expiry else None,
        )

    total = await state.active_mailboxes()
    summary = {
        "stale": len(stale),
        "active": len(total),
        "threshold_hours": settings.stale_after_hours,
    }
    if stale:
        log.warning("stale mailboxes detected", **summary)
    else:
        log.info("freshness check clean", **summary)
    return summary | {"stale_mailboxes": [m.email for m in stale]}
