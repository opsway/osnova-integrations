"""The two failure modes, and the ordering bug that makes one of them worse."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from google_reader.gmail import HistoryPage, MailboxUnavailableError
from google_reader.state import MailboxState

from .conftest import make_raw

# -- the anchor ordering ---------------------------------------------------


async def test_reconcile_reads_history_anchor_before_listing(
    ingestor, fake_gmail, fake_state
):
    """historyId must be captured BEFORE the message listing starts.

    If the anchor were taken afterwards, any mail arriving during the rescan
    would be in neither the listing nor the following delta — a permanent,
    silent gap. This asserts the call order, which is the only way to catch a
    refactor that moves the anchor.
    """
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1)}
    fake_gmail.list_pages = [["m1"]]
    fake_state.docs["alice@example.com"] = MailboxState(
        email="alice@example.com", history_id="100"
    )

    await ingestor.reconcile("alice@example.com")

    profile_at = fake_gmail.first_index("get_profile")
    list_at = fake_gmail.first_index("list_message_ids")
    assert profile_at != -1, "reconcile must anchor on the current historyId"
    assert list_at != -1
    assert profile_at < list_at, (
        "the historyId anchor was captured after listing began — this reintroduces "
        "the silent-gap race for mail arriving mid-reconcile"
    )


async def test_reconcile_checkpoints_to_the_anchor_not_to_latest(
    ingestor, fake_gmail, fake_state
):
    fake_gmail.profile_history_id = "5555"
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1)}
    fake_gmail.list_pages = [["m1"]]

    await ingestor.reconcile("alice@example.com")

    assert fake_state.docs["alice@example.com"].history_id == "5555"


# -- history 404 -> automatic reconcile ------------------------------------


async def test_history_404_falls_back_to_reconcile_automatically(
    ingestor, fake_gmail, fake_state, fake_publisher, history_too_old
):
    """A stale checkpoint is routine, not an incident. It must self-heal."""
    fake_state.docs["alice@example.com"] = MailboxState(
        email="alice@example.com",
        history_id="1",
        last_internal_date=datetime.now(UTC) - timedelta(days=3),
    )
    fake_gmail.history_raises = history_too_old
    fake_gmail.messages = {"m9": make_raw("m9", days_ago=1)}
    fake_gmail.list_pages = [["m9"]]

    result = await ingestor.sync_mailbox("alice@example.com")

    assert result.resynced is True
    assert result.ingested == 1
    assert fake_state.resyncs == ["alice@example.com"]
    assert {r.gmail_id for r in fake_publisher.messages} == {"m9"}


async def test_resync_is_counted_for_rate_alerting(
    ingestor, fake_gmail, fake_state, history_too_old
):
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="1")
    fake_gmail.history_raises = history_too_old
    fake_gmail.list_pages = [[]]

    await ingestor.sync_mailbox("a@example.com")

    assert fake_state.docs["a@example.com"].resync_count == 1


# -- quiet mailboxes -------------------------------------------------------


async def test_empty_delta_still_advances_checkpoint(
    ingestor, fake_gmail, fake_state
):
    """This is what stops quiet mailboxes ageing out of the change-log window.

    A mailbox with no traffic never moves its own checkpoint, so it is the one
    that goes stale. Advancing on an empty delta is the fix.
    """
    fake_state.docs["quiet@example.com"] = MailboxState(
        email="quiet@example.com", history_id="100"
    )
    fake_gmail.profile_history_id = "777"
    fake_gmail.history_pages = [
        HistoryPage(added=[], next_page_token=None, history_id="777")
    ]

    result = await ingestor.sync_mailbox("quiet@example.com")

    assert result.ingested == 0
    assert fake_state.docs["quiet@example.com"].history_id == "777", (
        "checkpoint did not advance on an empty delta; quiet mailboxes will "
        "eventually 404 and need a full reconcile"
    )


# -- delta correctness -----------------------------------------------------


async def test_deletions_are_not_requested_or_published(
    ingestor, fake_gmail, fake_state, fake_publisher
):
    """The deletion path is gone, at source.

    Gmail reports messagesDeleted for the whole mailbox with no notion of when
    this pipeline started, so under forward-only ingest most of them
    are for mail that was never published — Spam and Trash auto-purge at 30
    days keeps generating them for pre-go-live mail indefinitely. Measured at
    40% of everything on the queue. `history()` no longer asks for the type,
    and there is no DeletionRecord to publish.
    """
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.messages = {"keep": make_raw("keep")}
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "keep"}], next_page_token=None, history_id="11")
    ]

    result = await ingestor.sync_mailbox("a@example.com")

    assert {r.gmail_id for r in fake_publisher.messages} == {"keep"}
    assert result.ingested == 1
    assert not hasattr(result, "deleted"), "SyncResult still carries a deletion count"
    assert not hasattr(fake_publisher, "publish_deletions"), (
        "the publisher still exposes a deletion path"
    )
    assert not hasattr(HistoryPage, "deleted") and "deleted" not in HistoryPage.__annotations__, (
        "HistoryPage still models deletions"
    )


async def test_history_does_not_request_the_messagedeleted_type():
    """The narrowest possible check that we stopped asking Gmail for deletions.

    Asserted on the request, not the response: a HistoryPage with no `deleted`
    field would silently pass while we still paged through deletion entries.
    """
    import inspect

    from google_reader.gmail import GmailClient

    src = inspect.getsource(GmailClient.history)
    assert '"messageAdded"' in src
    assert "messageDeleted" not in src


async def test_duplicate_added_ids_are_collapsed_within_a_batch(
    ingestor, fake_gmail, fake_state, fake_publisher
):
    """One message touched several times shows up once per history entry."""
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.messages = {"dupe": make_raw("dupe")}
    fake_gmail.history_pages = [
        HistoryPage(
            added=[{"id": "dupe"}, {"id": "dupe"}],
            next_page_token="1",
            history_id="11",
        ),
        HistoryPage(added=[{"id": "dupe"}], next_page_token=None, history_id="12"),
    ]

    result = await ingestor.sync_mailbox("a@example.com")

    assert len(fake_publisher.messages) == 1
    assert result.ingested == 1


# -- reconcile bounding ----------------------------------------------------


async def test_reconcile_skips_ids_already_in_recent_cache(
    ingestor, fake_gmail, fake_state
):
    """The expensive part is one messages.get per message. Known ids skip it."""
    fake_state.docs["a@example.com"] = MailboxState(
        email="a@example.com",
        history_id="1",
        recent_ids=["m1", "m2"],
        last_internal_date=datetime.now(UTC) - timedelta(days=1),
    )
    fake_gmail.messages = {"m3": make_raw("m3", days_ago=0)}
    fake_gmail.list_pages = [["m1", "m2", "m3"]]

    await ingestor.reconcile("a@example.com")

    fetched = [mid for op, mid in fake_gmail.calls if op == "get_metadata"]
    assert fetched == ["m3"], f"refetched already-known messages: {fetched}"


async def test_reconcile_stops_once_below_the_floor(ingestor, fake_gmail, fake_state):
    """Newest-first ordering means the floor is a hard stop, not a filter."""
    fake_state.docs["a@example.com"] = MailboxState(
        email="a@example.com",
        history_id="1",
        last_internal_date=datetime.now(UTC) - timedelta(days=1),
    )
    # page 0 is recent, page 1 is far older than the 14-day lookback
    fake_gmail.messages = {
        "recent": make_raw("recent", days_ago=0),
        "ancient": make_raw("ancient", days_ago=400),
        "never": make_raw("never", days_ago=500),
    }
    fake_gmail.list_pages = [["recent"], ["ancient"], ["never"]]

    await ingestor.reconcile("a@example.com")

    fetched = [mid for op, mid in fake_gmail.calls if op == "get_metadata"]
    assert "never" not in fetched, "reconcile walked past the floor into old mail"


async def test_reconcile_respects_page_cap(ingestor, fake_gmail, fake_state):
    """A misconfigured floor must not walk an entire mailbox forever."""
    from google_reader.ingest import MAX_RECONCILE_PAGES

    fake_gmail.list_pages = [[f"m{i}"] for i in range(MAX_RECONCILE_PAGES + 50)]
    for i in range(MAX_RECONCILE_PAGES + 50):
        fake_gmail.messages[f"m{i}"] = make_raw(f"m{i}", days_ago=0)

    await ingestor.reconcile("a@example.com", full=True)

    listings = [c for c in fake_gmail.calls if c[0] == "list_message_ids"]
    assert len(listings) <= MAX_RECONCILE_PAGES


# -- forward-only mode -----------------------------------------------------


async def test_forward_only_never_looks_at_historical_mail(
    ingestor, fake_gmail, fake_state, fake_publisher, settings
):
    """With initial_backfill_days=0, no historical mail is listed OR fetched.

    "Never listed" is a stronger claim than "fetched and filtered", and it is
    the claim the DPIA makes. So this asserts the absence of the API calls,
    not merely the absence of published records.
    """
    settings.initial_backfill_days = 0
    fake_gmail.profile_history_id = "4242"
    # Plant history that would be found if anything did go looking.
    fake_gmail.messages = {"old": make_raw("old", days_ago=500)}
    fake_gmail.list_pages = [["old"]]

    result = await ingestor.sync_mailbox("newhire@example.com")

    ops = [op for op, _ in fake_gmail.calls]
    assert "list_message_ids" not in ops, "forward-only mode listed historical mail"
    assert "get_metadata" not in ops, "forward-only mode fetched historical mail"
    assert fake_publisher.messages == []
    # But it must still anchor, or the first delta has no checkpoint.
    assert fake_state.docs["newhire@example.com"].history_id == "4242"
    assert result.skipped == "forward-only anchor"


async def test_forward_only_anchor_lets_the_next_delta_flow(
    ingestor, fake_gmail, fake_state, fake_publisher, settings
):
    """After anchoring, new mail must be picked up normally."""
    settings.initial_backfill_days = 0
    fake_gmail.profile_history_id = "100"

    await ingestor.sync_mailbox("newhire@example.com")
    assert fake_publisher.messages == []

    # Now a message arrives.
    fake_gmail.messages = {"fresh": make_raw("fresh", days_ago=0)}
    fake_gmail.history_pages = [
        HistoryPage(
            added=[{"id": "fresh"}], next_page_token=None, history_id="101"
        )
    ]

    result = await ingestor.sync_mailbox("newhire@example.com")

    assert result.ingested == 1
    assert {r.gmail_id for r in fake_publisher.messages} == {"fresh"}


# -- exclusions and unavailable mailboxes ----------------------------------


async def test_excluded_ou_is_never_read(ingestor, fake_gmail, fake_state):
    """The opt-out OU must short-circuit before any Gmail call happens."""
    fake_state.docs["hr@example.com"] = MailboxState(
        email="hr@example.com",
        history_id="5",
        org_unit_path="/Excluded",
    )

    result = await ingestor.sync_mailbox("hr@example.com")

    assert result.skipped == "excluded OU"
    assert fake_gmail.calls == [], "an excluded mailbox was contacted anyway"


async def test_nested_excluded_ou_is_also_excluded(ingestor, fake_gmail, fake_state):
    fake_state.docs["x@example.com"] = MailboxState(
        email="x@example.com",
        history_id="5",
        org_unit_path="/Excluded/Contractors",
    )

    result = await ingestor.sync_mailbox("x@example.com")

    assert result.skipped == "excluded OU"
    assert fake_gmail.calls == []


async def test_unavailable_mailbox_is_marked_not_retried_forever(
    ingestor, fake_gmail, fake_state
):
    """A Google Group or suspended user looks like this. Mark it and move on."""
    fake_state.docs["info@example.com"] = MailboxState(
        email="info@example.com", history_id="5"
    )
    fake_gmail.history_raises = MailboxUnavailableError(400, "failedPrecondition")

    result = await ingestor.sync_mailbox("info@example.com")

    assert result.skipped == "unavailable"
    assert fake_state.docs["info@example.com"].status == "unavailable"
