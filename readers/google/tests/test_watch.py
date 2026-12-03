"""Freshness detection and its own heartbeat."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from google_reader import metrics, watch
from google_reader.state import MailboxState


@pytest.fixture
def emitted(monkeypatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        metrics, "emit", lambda m, value=1, **labels: seen.append((m, labels))
    )
    return seen


async def test_heartbeat_emitted_even_when_nothing_is_stale(
    fake_state, settings, emitted
):
    """The absence of this heartbeat is what detects a dead watchdog."""
    fake_state.docs["a@example.com"] = MailboxState(
        email="a@example.com", status="active", last_notification_at=datetime.now(UTC)
    )

    await watch.check_freshness(fake_state, settings)

    assert any(m == metrics.FRESHNESS_RAN for m, _ in emitted), (
        "no heartbeat emitted on a clean run — a dead freshness check would be "
        "indistinguishable from a healthy fleet"
    )


async def test_heartbeat_emitted_before_the_checks_that_could_throw(
    fake_state, settings, emitted, monkeypatch
):
    """If the stale query explodes, the heartbeat must already be out."""

    async def boom(_hours):
        raise RuntimeError("firestore unavailable")

    monkeypatch.setattr(fake_state, "stale_mailboxes", boom)

    with pytest.raises(RuntimeError):
        await watch.check_freshness(fake_state, settings)

    assert emitted and emitted[0][0] == metrics.FRESHNESS_RAN, (
        "heartbeat must be emitted first, or a broken freshness check both fails "
        "AND goes undetected"
    )


async def test_stale_mailbox_reported_with_diagnostic_labels(
    fake_state, settings, emitted
):
    old = datetime.now(UTC) - timedelta(hours=99)
    fake_state.docs["quiet@example.com"] = MailboxState(
        email="quiet@example.com",
        status="active",
        last_notification_at=old,
        watch_expiry=datetime.now(UTC) - timedelta(days=1),
    )

    result = await watch.check_freshness(fake_state, settings)

    assert result["stale"] == 1
    assert result["stale_mailboxes"] == ["quiet@example.com"]
    stale_events = [labels for m, labels in emitted if m == metrics.STALE_MAILBOX]
    assert len(stale_events) == 1
    # The expiry is the first thing you want when triaging.
    assert stale_events[0]["mailbox"] == "quiet@example.com"
    assert stale_events[0]["watch_expiry"] is not None


async def test_never_notified_mailbox_counts_as_stale(fake_state, settings, emitted):
    """A mailbox that never received a push is stale, not exempt."""
    fake_state.docs["new@example.com"] = MailboxState(
        email="new@example.com", status="active", last_notification_at=None
    )

    result = await watch.check_freshness(fake_state, settings)

    assert result["stale"] == 1


async def test_excluded_mailboxes_are_not_flagged_stale(fake_state, settings, emitted):
    """An opted-out mailbox is silent by design and must not page anyone."""
    fake_state.docs["hr@example.com"] = MailboxState(
        email="hr@example.com",
        status="excluded",
        org_unit_path="/Excluded",
        last_notification_at=None,
    )

    result = await watch.check_freshness(fake_state, settings)

    assert result["stale"] == 0, "an excluded mailbox was reported as stale"
