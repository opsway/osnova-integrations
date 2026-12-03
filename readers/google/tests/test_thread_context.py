"""Thread context on the record and gzip on the wire.

The case these exist for: a message whose entire payload is "Yes, I confirm".
Nothing can be extracted from it alone, and the graph holds no bodies to
reconstruct the question from — so the context has to travel with the record.
"""

from __future__ import annotations

import gzip
import json

import pytest

from google_reader.config import Settings
from google_reader.gmail import HistoryPage
from google_reader.ingest import Ingestor
from google_reader.models import MessageRecord
from google_reader.publisher import MAX_PUBLISH_BYTES
from google_reader.state import MailboxState

from .conftest import make_raw


@pytest.fixture
def ctx_settings() -> Settings:
    return Settings(
        identity_project_id="test-ident",
        reader_sa_email="mail-reader@test-ident.iam.gserviceaccount.com",
        topic_project_id="test-graph",
        gmail_push_topic="projects/test-ident/topics/gmail-changes",
        workspace_domain="example.com",
        directory_admin_email="admin@example.com",
        include_bodies=True,
        include_thread_context=True,
        max_thread_context_chars=400_000,
        max_thread_message_chars=20_000,
    )


@pytest.fixture
def ctx_ingestor(fake_gmail, fake_state, fake_publisher, ctx_settings) -> Ingestor:
    return Ingestor(fake_gmail, fake_state, fake_publisher, ctx_settings)


def _thread(*raws) -> dict:
    return {"id": "t1", "messages": list(raws)}


# -- the "Yes, I confirm" case ---------------------------------------------


async def test_reply_carries_the_prior_thread_as_context(
    ctx_ingestor, fake_gmail, fake_state, fake_publisher
):
    parent = make_raw(
        "p1",
        minutes_ago=90,
        body="Can you confirm the SOW scope by Friday?",
        sender="client@acme.com",
    )
    reply = make_raw(
        "r1",
        minutes_ago=10,
        body="Yes, I confirm",
        sender="vlee@example.com",
        in_reply_to="p1@mail.example.com",
        references=["p1@mail.example.com"],
    )
    fake_gmail.messages = {"r1": reply}
    fake_gmail.threads = {"t1": _thread(parent, reply)}
    fake_state.docs["vlee@example.com"] = MailboxState(
        email="vlee@example.com", history_id="10"
    )
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "r1"}], next_page_token=None, history_id="11")
    ]

    await ctx_ingestor.sync_mailbox("vlee@example.com")

    (rec,) = fake_publisher.messages
    assert rec.body_text == "Yes, I confirm"
    assert [c.body_text for c in rec.thread_context] == [
        "Can you confirm the SOW scope by Friday?"
    ]
    assert rec.thread_context[0].sender.email == "client@acme.com"
    assert rec.thread_context_truncated is False


async def test_context_excludes_the_message_itself(
    ctx_ingestor, fake_gmail, fake_state, fake_publisher
):
    """Carrying it twice would have the analyst counting one claim as two."""
    parent = make_raw("p1", minutes_ago=90, body="question?")
    reply = make_raw(
        "r1", minutes_ago=10, body="answer", in_reply_to="p1@mail.example.com"
    )
    fake_gmail.messages = {"r1": reply}
    fake_gmail.threads = {"t1": _thread(parent, reply)}
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "r1"}], next_page_token=None, history_id="11")
    ]

    await ctx_ingestor.sync_mailbox("a@example.com")

    (rec,) = fake_publisher.messages
    assert [c.body_text for c in rec.thread_context] == ["question?"]


async def test_context_excludes_messages_newer_than_the_record(
    ctx_ingestor, fake_gmail, fake_state, fake_publisher
):
    """A record is a point-in-time statement: what had been said *before* it.

    On a reconcile of an older message the thread may already contain newer
    replies. Including them would make the record's meaning depend on when it
    happened to be reprocessed.
    """
    older = make_raw("p1", minutes_ago=90, body="first")
    target = make_raw(
        "r1", minutes_ago=50, body="second", in_reply_to="p1@mail.example.com"
    )
    newer = make_raw(
        "r2", minutes_ago=5, body="third", in_reply_to="r1@mail.example.com"
    )
    fake_gmail.messages = {"r1": target}
    fake_gmail.threads = {"t1": _thread(older, target, newer)}
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "r1"}], next_page_token=None, history_id="11")
    ]

    await ctx_ingestor.sync_mailbox("a@example.com")

    (rec,) = fake_publisher.messages
    assert [c.body_text for c in rec.thread_context] == ["first"]


async def test_context_is_oldest_first_by_internal_date_not_header_date(
    ctx_ingestor, fake_gmail, fake_state, fake_publisher
):
    a = make_raw("m1", minutes_ago=300, body="one")
    b = make_raw("m2", minutes_ago=200, body="two")
    c = make_raw("m3", minutes_ago=100, body="three")
    target = make_raw(
        "z", minutes_ago=1, body="last", in_reply_to="m3@mail.example.com"
    )
    fake_gmail.messages = {"z": target}
    # deliberately shuffled — Gmail does not promise thread ordering
    fake_gmail.threads = {"t1": _thread(c, target, a, b)}
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "z"}], next_page_token=None, history_id="11")
    ]

    await ctx_ingestor.sync_mailbox("a@example.com")

    (rec,) = fake_publisher.messages
    assert [m.body_text for m in rec.thread_context] == ["one", "two", "three"]


# -- the call is not made when there is nothing to fetch -------------------


async def test_standalone_message_does_not_fetch_a_thread(
    ctx_ingestor, fake_gmail, fake_state, fake_publisher
):
    """No In-Reply-To and no References means nothing earlier exists.

    This is most mail, and skipping it is what stops thread context doubling
    the API calls for the whole pipeline — and stops a standalone message
    triggering a read of anything older than itself.
    """
    fake_gmail.messages = {"m1": make_raw("m1", body="hello, no thread")}
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "m1"}], next_page_token=None, history_id="11")
    ]

    await ctx_ingestor.sync_mailbox("a@example.com")

    assert ("get_thread", "t1") not in fake_gmail.calls
    (rec,) = fake_publisher.messages
    assert rec.thread_context == []


async def test_thread_context_disabled_never_calls_get_thread(
    ingestor, fake_gmail, fake_state, fake_publisher
):
    """Default settings: bodies off, context off. Must not touch threads.get."""
    fake_gmail.messages = {
        "r1": make_raw("r1", body="reply", in_reply_to="p1@mail.example.com")
    }
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "r1"}], next_page_token=None, history_id="11")
    ]

    await ingestor.sync_mailbox("a@example.com")

    assert not any(c[0] == "get_thread" for c in fake_gmail.calls)


async def test_get_thread_refuses_when_context_is_disabled(settings):
    """Belt and braces: the client itself refuses, not just the caller.

    threads.get on a reply reads mail from before go-live. A deployment that
    has not opted into that must not be one refactor away from doing it.
    """
    import httpx

    from google_reader.gmail import GmailClient

    class _Imp:
        async def token(self, *a, **k):
            raise AssertionError("must not reach the network")

    client = GmailClient(_Imp(), httpx.AsyncClient(), settings)
    with pytest.raises(RuntimeError, match="thread context disabled"):
        await client.get_thread("a@example.com", "t1")


# -- failure must not lose the message ------------------------------------


async def test_thread_fetch_failure_degrades_to_no_context(
    ctx_ingestor, fake_gmail, fake_state, fake_publisher
):
    """Context is an enrichment. The record without it is still correct."""
    fake_gmail.messages = {
        "r1": make_raw("r1", body="reply", in_reply_to="p1@mail.example.com")
    }
    fake_gmail.thread_raises = RuntimeError("gmail 500")
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "r1"}], next_page_token=None, history_id="11")
    ]

    result = await ctx_ingestor.sync_mailbox("a@example.com")

    assert result.ingested == 1, "a failed thread fetch must not lose the message"
    (rec,) = fake_publisher.messages
    assert rec.body_text == "reply"
    assert rec.thread_context == []


# -- truncation ------------------------------------------------------------


async def test_truncation_keeps_the_newest_and_flags_it(
    fake_gmail, fake_state, fake_publisher, ctx_settings
):
    """The antecedent of "Yes, I confirm" is the message just before it.

    So the budget is spent newest-first and the *oldest* messages are dropped.
    """
    tight = ctx_settings.model_copy(
        update={"max_thread_context_chars": 25, "max_thread_message_chars": 100}
    )
    ing = Ingestor(fake_gmail, fake_state, fake_publisher, tight)

    old = make_raw("m1", minutes_ago=300, body="AAAAAAAAAAAAAAAAAAAA")
    mid = make_raw("m2", minutes_ago=200, body="BBBBBBBBBBBBBBBBBBBB")
    target = make_raw(
        "z", minutes_ago=1, body="yes", in_reply_to="m2@mail.example.com"
    )
    fake_gmail.messages = {"z": target}
    fake_gmail.threads = {"t1": _thread(old, mid, target)}
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "z"}], next_page_token=None, history_id="11")
    ]

    await ing.sync_mailbox("a@example.com")

    (rec,) = fake_publisher.messages
    assert [m.body_text for m in rec.thread_context] == ["BBBBBBBBBBBBBBBBBBBB"]
    assert rec.thread_context_truncated is True


# -- thread_key: stable across mailboxes ----------------------------------


def test_thread_key_is_the_reply_chain_root(settings):
    rec = MessageRecord.from_gmail(
        make_raw(
            "r3",
            in_reply_to="r2@mail.example.com",
            references=["root@mail.example.com", "r2@mail.example.com"],
        ),
        mailbox="a@example.com",
        domain="example.com",
    )
    assert rec.thread_key == "root@mail.example.com"


def test_thread_key_falls_back_to_in_reply_to_then_self(settings):
    only_irt = MessageRecord.from_gmail(
        make_raw("r2", in_reply_to="root@mail.example.com"),
        mailbox="a@example.com",
        domain="example.com",
    )
    assert only_irt.thread_key == "root@mail.example.com"

    starter = MessageRecord.from_gmail(
        make_raw("root"), mailbox="a@example.com", domain="example.com"
    )
    assert starter.thread_key == "root@mail.example.com"


def test_thread_key_is_identical_across_mailboxes_where_thread_id_is_not():
    """The whole point of thread_key.

    Gmail assigns a different threadId and a different gmail_id per mailbox.
    References is a header, so it is byte-identical in every copy — which makes
    it the only key that can collapse one conversation seen in six mailboxes.
    """
    raw_a = make_raw("copyA", thread="thread-in-A", references=["root@x"])
    raw_b = make_raw("copyB", thread="thread-in-B", references=["root@x"])

    a = MessageRecord.from_gmail(raw_a, mailbox="vlee@example.com", domain="example.com")
    b = MessageRecord.from_gmail(raw_b, mailbox="timul@example.com", domain="example.com")

    assert a.thread_id != b.thread_id
    assert a.gmail_id != b.gmail_id
    assert a.thread_key == b.thread_key == "root@x"


# -- gzip on the wire -------------------------------------------


class _CapturingPublisher:
    """Exercises the real encode/shed path, captures what would go on the wire."""

    def __init__(self, **kw):
        from google_reader.publisher import Publisher

        self.items: list[tuple[bytes, dict]] = []
        real = Publisher.__new__(Publisher)
        real._topic = "projects/p/topics/t"
        real._compress_above = kw.get("compress_above_bytes", 16_384)
        real._publish = self._capture
        self.real = real

    async def _capture(self, items):
        self.items.extend(items)
        return len(items)


def _record(body: str, context_bodies: list[str] | None = None) -> MessageRecord:
    from google_reader.models import ThreadMessage

    return MessageRecord(
        gmail_id="g1",
        thread_id="t1",
        rfc822_message_id="m1@x",
        thread_key="root@x",
        mailbox="a@example.com",
        body_text=body,
        thread_context=[ThreadMessage(body_text=b) for b in (context_bodies or [])],
    )


async def test_small_records_stay_plain_json():
    pub = _CapturingPublisher(compress_above_bytes=16_384)
    await pub.real.publish_messages([_record("short")])

    (data, attrs) = pub.items[0]
    assert "content_encoding" not in attrs
    assert json.loads(data)["body_text"] == "short"


async def test_large_records_are_gzipped_and_self_describing():
    pub = _CapturingPublisher(compress_above_bytes=1_024)
    body = "the quick brown fox jumps over the lazy dog. " * 2_000
    await pub.real.publish_messages([_record(body)])

    (data, attrs) = pub.items[0]
    assert attrs["content_encoding"] == "gzip"
    assert len(data) < len(body), "compression did not shrink prose"
    assert json.loads(gzip.decompress(data))["body_text"] == body


async def test_identity_keys_are_on_the_envelope_for_dedupe_without_decompressing():
    pub = _CapturingPublisher(compress_above_bytes=1)
    await pub.real.publish_messages([_record("x")])

    (_, attrs) = pub.items[0]
    assert attrs["thread_key"] == "root@x"
    assert attrs["rfc822_message_id"] == "m1@x"


async def test_oversize_sheds_thread_context_before_body():
    """The body is the only copy of its content; context is reconstructible.

    The pre- ordering dropped body_text first, which on a fat record
    threw away the citation in order to keep the context.
    """
    pub = _CapturingPublisher(compress_above_bytes=10**9)  # force no compression
    # Incompressible-ish filler so the shed path is actually reached.
    import random

    random.seed(7)
    chunk = "".join(random.choice("abcdefghijklmnop") for _ in range(200_000))
    rec = _record("the important new sentence", [chunk] * 60)
    assert len(rec.model_dump_json()) > MAX_PUBLISH_BYTES

    await pub.real.publish_messages([rec])

    (data, attrs) = pub.items[0]
    payload = json.loads(data)
    assert payload["body_text"] == "the important new sentence"
    assert payload["thread_context"] == []
    assert payload["thread_context_truncated"] is True
    assert attrs["has_body"] == "true"
