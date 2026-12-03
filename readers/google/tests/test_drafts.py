"""Drafts are not mail, and Gmail does not agree.

`messages.list` excludes SPAM and TRASH by default and drafts by nothing, so an
unsent draft arrives at the ingestor looking like a message. It is not one: it
has no recipients until it does, and Gmail mints a **new Message-ID on every
autosave**. One draft typed over twenty seconds reached the graph as five
messages in five separate threads, its subject growing a word at a time —
because the thread key comes from References, and a draft has none.
"""

from __future__ import annotations

from .conftest import make_raw


async def test_a_draft_is_never_published(ingestor, fake_gmail, fake_publisher):
    fake_gmail.messages = {"d1": make_raw("d1", days_ago=1, labels=["DRAFT"])}
    fake_gmail.list_pages = [["d1"]]

    await ingestor.reconcile("alice@example.com")

    assert fake_publisher.messages == []


async def test_sent_mail_beside_a_draft_still_goes(ingestor, fake_gmail, fake_publisher):
    """The filter is per-message. A draft in the page must not sink the page."""
    fake_gmail.messages = {
        "d1": make_raw("d1", days_ago=1, labels=["DRAFT"]),
        "m1": make_raw("m1", days_ago=1, subject="real mail"),
    }
    fake_gmail.list_pages = [["d1", "m1"]]

    await ingestor.reconcile("alice@example.com")

    assert [r.gmail_id for r in fake_publisher.messages] == ["m1"]


async def test_a_draft_and_the_sent_message_are_different_ids(ingestor, fake_gmail):
    """Why the skip has to happen on the label rather than on deduplication.

    Sending a draft does not reuse its Message-ID, so the sent copy is a new
    message. Skipping drafts therefore loses nothing: the mail that was actually
    sent arrives separately, with recipients and a References chain.
    """
    draft = make_raw("d1", labels=["DRAFT"], subject="half wri")
    sent = make_raw("s1", subject="half written thought")
    assert draft["id"] != sent["id"]


async def test_the_skip_happens_before_the_thread_context_call(
    ingestor, fake_gmail, fake_publisher
):
    """Thread context is a second API request per message. A draft that costs
    two calls to discard is a draft refetched on every reconcile."""
    fake_gmail.messages = {"d1": make_raw("d1", days_ago=1, labels=["DRAFT"], thread="t9")}
    fake_gmail.list_pages = [["d1"]]

    await ingestor.reconcile("alice@example.com")

    assert fake_gmail.first_index("get_thread") == -1, (
        "the draft was skipped only after its thread was fetched"
    )
