"""Embedding in the reader.

The properties worth guarding are the ones whose failure is silent: a wrong
batch split shows up as a 400 in production, an unnormalised slice ranks wrongly
but plausibly, and an embed failure that raises would cost a message whose body
exists nowhere else.
"""

from __future__ import annotations

import pytest

from google_reader import embed
from google_reader.config import Settings
from google_reader.gmail import HistoryPage
from google_reader.ingest import Ingestor
from google_reader.state import MailboxState

from .conftest import make_raw

# -- batching against both API limits --------------------------------------


def test_batches_split_on_token_budget_not_just_count():
    """200 short messages fit in one request; 200 long ones are a 400."""
    long = "x" * (embed.CHARS_PER_TOKEN * 4000)  # ~4000 tokens each
    out = embed.batches([long] * 10)
    assert len(out) > 1, "token budget ignored — Vertex will reject this"
    for group in out:
        assert sum(embed.est_tokens(t) for t in group) <= embed.TOKEN_BUDGET or len(group) == 1


def test_batches_respect_the_instance_ceiling():
    out = embed.batches(["hi"] * (embed.MAX_INSTANCES * 2 + 5))
    assert all(len(g) <= embed.MAX_INSTANCES for g in out)


def test_batches_never_drop_or_empty():
    texts = ["a", "b" * 5000, "c"]
    assert sum(len(g) for g in embed.batches(texts)) == len(texts)
    assert all(g for g in embed.batches(texts))


# -- the Matryoshka slice ---------------------------------------------------


def test_truncate_slices_and_renormalises():
    v = [3.0, 4.0] + [1.0] * 100
    out = embed.truncate(v, dims=2)
    assert out == pytest.approx([0.6, 0.8])
    assert sum(x * x for x in out) == pytest.approx(1.0)


def test_truncate_survives_a_zero_vector():
    assert embed.truncate([0.0, 0.0], dims=2) == [0.0, 0.0]


# -- truncation ------------------------------------------------------------


def test_fit_keeps_the_subject_when_a_body_is_too_long():
    """The subject is prepended, so trimming from the front would drop it.

    An earlier version kept the end of the text, which was right while a
    thread-wide document existed. With only the per-message document left it
    silently discarded the most topical field in the record for any body over
    ~6,100 characters — and MAX_BODY_CHARS allows 100,000.
    """
    doc = embed.message_document("Re: Q3 invoicing and revised SOW scope",
                                 "x" * 9000)
    out, cut = embed.fit(doc)
    assert cut is True
    assert out.startswith("Re: Q3 invoicing and revised SOW scope")


def test_fit_leaves_short_text_alone():
    out, cut = embed.fit("  hello   world ")
    assert (out, cut) == ("hello world", False)


def test_text_hash_is_of_the_truncated_text():
    """Two bodies differing only past the cut must produce the same hash.

    Otherwise every run would see the record as changed and re-embed it
    forever — the failure mode is invisible: everything works and the bill
    grows.
    """
    a, _ = embed.fit("HEAD-" + "same " * embed.MAX_CHARS + "tail-A")
    b, _ = embed.fit("HEAD-" + "same " * embed.MAX_CHARS + "tail-B")
    assert embed.text_hash(a) == embed.text_hash(b)


# -- the document -----------------------------------------------------------


def test_message_document_is_subject_plus_own_body_only():
    doc = embed.message_document("Re: SOW", "Yes, I confirm")
    assert doc == "Re: SOW Yes, I confirm"


# -- disabled and failing paths --------------------------------------------


async def test_embedder_disabled_without_a_project():
    e = embed.Embedder(project="")
    assert e.enabled is False
    assert await e.encode(["a", "b"]) == [[], []]
    await e.close()


class _BoomEmbedder:
    enabled = True
    model = "test-model"

    async def encode(self, texts):
        raise RuntimeError("vertex on fire")


class _FakeEmbedder:
    enabled = True
    model = "test-model"

    def __init__(self):
        self.calls: list[list[str]] = []

    async def encode(self, texts):
        self.calls.append(list(texts))
        # Native width so truncate() has something to slice. The varying value
        # goes in ONE component, not all of them: a constant vector normalises
        # to the same unit vector whatever the constant, so [k]*768 would make
        # every "different" vector compare equal after truncate().
        return [[float(i + 1)] + [1.0] * 767 for i, _ in enumerate(texts)]


@pytest.fixture
def ctx_gmail_reply(fake_gmail):
    """A reply whose thread carries one earlier message."""
    parent = make_raw("p1", minutes_ago=90, body="Please approve the SOW scope")
    reply = make_raw("r1", minutes_ago=5, body="Yes, I confirm",
                     in_reply_to="p1@mail.example.com",
                     references=["p1@mail.example.com"])
    fake_gmail.messages = {"r1": reply}
    fake_gmail.threads = {"t1": {"id": "t1", "messages": [parent, reply]}}
    return fake_gmail, "r1"


def _settings(**over) -> Settings:
    base = dict(
        identity_project_id="test-ident",
        reader_sa_email="mail-reader@test-ident.iam.gserviceaccount.com",
        topic_project_id="test-graph",
        gmail_push_topic="projects/test-ident/topics/gmail-changes",
        workspace_domain="example.com",
        directory_admin_email="admin@example.com",
        include_bodies=True,
        include_thread_context=True,
        embed_project="test-embed",
    )
    base.update(over)
    return Settings(**base)


async def _run(ingestor, fake_gmail, fake_state, msg_id="m1", **raw_kw):
    fake_gmail.messages = {msg_id: make_raw(msg_id, **raw_kw)}
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": msg_id}], next_page_token=None, history_id="11")
    ]
    return await ingestor.sync_mailbox("a@example.com")


async def test_embed_failure_publishes_the_record_anyway(
    fake_gmail, fake_state, fake_publisher
):
    """An unsearchable record is recoverable. A dropped one is not — the body
    exists nowhere else once the Pub/Sub window closes."""
    ing = Ingestor(fake_gmail, fake_state, fake_publisher, _settings(), _BoomEmbedder())

    result = await _run(ing, fake_gmail, fake_state, body="hello")

    assert result.ingested == 1
    (rec,) = fake_publisher.messages
    assert rec.body_text == "hello"
    assert rec.vec == []


async def test_vectors_are_attached_and_sliced_to_index_width(
    fake_gmail, fake_state, fake_publisher
):
    fake = _FakeEmbedder()
    ing = Ingestor(fake_gmail, fake_state, fake_publisher, _settings(), fake)

    await _run(ing, fake_gmail, fake_state, body="hello", subject="Test")

    (rec,) = fake_publisher.messages
    assert len(rec.vec) == embed.INDEX_DIMS
    assert rec.vec_model == "test-model"
    assert rec.vec_dims == embed.INDEX_DIMS
    assert rec.vec_text_hash
    assert sum(x * x for x in rec.vec) == pytest.approx(1.0)


async def test_thread_context_is_not_embedded(
    ctx_gmail_reply, fake_state, fake_publisher
):
    """One document per message, even when the record carries a whole thread.

    A thread-wide vector was built, measured and removed: search
    reaches a terse reply through its thread rather than by matching it
    directly, so a second vector paid Vertex to replace a graph traversal.
    thread_context still travels on the record for the analyst to read.
    """
    fake_gmail, msg_id = ctx_gmail_reply
    fake = _FakeEmbedder()
    ing = Ingestor(fake_gmail, fake_state, fake_publisher, _settings(), fake)

    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": msg_id}], next_page_token=None, history_id="11")
    ]
    await ing.sync_mailbox("a@example.com")

    assert len(fake.calls) == 1
    assert len(fake.calls[0]) == 1, "one document per message, not two"
    (doc,) = fake.calls[0]
    assert "Please approve the SOW scope" not in doc, "the thread was embedded"
    assert "Yes, I confirm" in doc

    (rec,) = fake_publisher.messages
    assert len(rec.vec) == embed.INDEX_DIMS
    assert len(rec.thread_context) == 1, "context must still reach the analyst"


async def test_no_embedding_without_bodies(fake_gmail, fake_state, fake_publisher):
    """Metadata mode has nothing to embed, and must not try."""
    s = _settings(include_bodies=False, include_thread_context=False)
    assert s.embedding_enabled is False


async def test_no_embedder_means_no_vectors_and_no_crash(
    fake_gmail, fake_state, fake_publisher
):
    ing = Ingestor(fake_gmail, fake_state, fake_publisher, _settings(), None)

    result = await _run(ing, fake_gmail, fake_state, body="hello")

    assert result.ingested == 1
    assert fake_publisher.messages[0].vec == []
