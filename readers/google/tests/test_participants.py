"""EXCLUDED_EMAIL_PARTICIPANTS: mail with an outside party is never published.

The failures guarded: the party's mail published (to Mind, the graph queues, Vertex) because
only one header or only the message itself was checked; a thread fetch that failed taken as
a thread without them; a malformed list starting a reader that excludes nothing; an excluded
message refetched on every reconcile.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from google_reader import participants
from google_reader.gmail import HistoryPage
from google_reader.ingest import Ingestor
from google_reader.state import MailboxState

from .conftest import make_raw

ENTRIES = frozenset({"crm@walled.example", "barred.example"})


def _with(raw: dict, **headers: str) -> dict:
    extra = [{"name": k.replace("_", "-"), "value": v} for k, v in headers.items()]
    raw["payload"]["headers"] += extra
    return raw


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"sender": "CRM <Crm@Walled.example>"}, True),
        ({"to": "x@client.com, crm@walled.example"}, True),
        ({"Cc": "crm@walled.example"}, True),
        ({"Bcc": "crm@walled.example"}, True),
        ({"Reply_To": "crm@walled.example"}, True),
        ({"Sender": "crm@walled.example"}, True),
        ({"to": "a@barred.example"}, True),
        ({"to": "a@mail.barred.example"}, True),
        ({"to": "other@walled.example"}, False),
        ({"to": "a@notbarred.example"}, False),
        ({"Subject": "about crm@walled.example"}, False),
    ],
)
def test_which_headers_exclude(headers, expected):
    headers = dict(headers)
    raw = make_raw(
        "m1",
        sender=headers.pop("sender", "alice@example.com"),
        to=headers.pop("to", "bob@client.com"),
    )
    assert participants.excluded([_with(raw, **headers)], ENTRIES) is expected
    assert participants.excluded([raw], frozenset()) is False


@pytest.mark.parametrize("raw", ["crm@walled.example", "barred.example, A@B.example", " , "])
def test_a_list_of_addresses_and_domains_is_taken(settings, raw):
    s = settings.model_copy(update={"excluded_email_participants": raw})
    assert s.excluded_participants == participants.parse(raw)


@pytest.mark.parametrize("raw", ["walled", "crm@", "crm walled.example", "*.walled.example"])
def test_a_malformed_list_stops_the_reader(settings, raw):
    with pytest.raises(ValidationError, match="EXCLUDED_EMAIL_PARTICIPANTS"):
        type(settings)(**{**settings.model_dump(), "excluded_email_participants": raw})


def _ingestor(fake_gmail, fake_state, fake_publisher, settings, *, context: bool) -> Ingestor:
    s = settings.model_copy(
        update={
            "excluded_email_participants": ",".join(sorted(ENTRIES)),
            "include_bodies": context,
            "include_thread_context": context,
        }
    )
    return Ingestor(fake_gmail, fake_state, fake_publisher, s)


def _delta(fake_gmail, fake_state, ids: list[str]) -> None:
    fake_state.docs["vlee@example.com"] = MailboxState(email="vlee@example.com", history_id="10")
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": i} for i in ids], next_page_token=None, history_id="11")
    ]


@pytest.mark.parametrize("context", [True, False])
async def test_an_internal_reply_to_mail_once_sent_to_them_is_not_published(
    fake_gmail, fake_state, fake_publisher, settings, context
):
    """The earlier message was *to* the party, so no sender in the context names them, and the
    context budget may not reach it at all: the thread's headers decide."""
    outbound = make_raw("p1", minutes_ago=90, to="crm@walled.example", body="Offer attached")
    reply = make_raw(
        "r1",
        minutes_ago=10,
        sender="vlee@example.com",
        to="alice@example.com",
        body="Did they answer?",
        in_reply_to="p1@mail.example.com",
        references=["p1@mail.example.com"],
    )
    unrelated = make_raw("u1", minutes_ago=5, thread="t2", body="Lunch?")
    fake_gmail.messages = {"r1": reply, "u1": unrelated}
    fake_gmail.threads = {"t1": {"id": "t1", "messages": [outbound, reply]}}
    _delta(fake_gmail, fake_state, ["r1", "u1"])

    ing = _ingestor(fake_gmail, fake_state, fake_publisher, settings, context=context)
    result = await ing.sync_mailbox("vlee@example.com")

    assert [r.gmail_id for r in fake_publisher.messages] == ["u1"]
    assert result.ingested == 1
    assert "r1" in fake_state.docs["vlee@example.com"].recent_ids, "excluded, so settled"
    calls = [name for name, _ in fake_gmail.calls]
    assert ("get_thread" if context else "get_thread_headers") in calls
    assert calls.count("get_thread") + calls.count("get_thread_headers") == 1


async def test_a_failed_thread_fetch_publishes_nothing_and_is_retried(
    fake_gmail, fake_state, fake_publisher, settings
):
    reply = make_raw("r1", body="reply", in_reply_to="p1@mail.example.com")
    fake_gmail.messages = {"r1": reply}
    fake_gmail.thread_raises = RuntimeError("gmail 500")
    _delta(fake_gmail, fake_state, ["r1"])

    ing = _ingestor(fake_gmail, fake_state, fake_publisher, settings, context=True)
    await ing.sync_mailbox("vlee@example.com")

    assert fake_publisher.messages == []
    assert "r1" not in fake_state.docs["vlee@example.com"].recent_ids


async def test_reconcile_does_not_fetch_an_excluded_message_twice(
    fake_gmail, fake_state, fake_publisher, settings
):
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1, sender="crm@walled.example")}
    fake_gmail.list_pages = [["m1"]]
    ing = _ingestor(fake_gmail, fake_state, fake_publisher, settings, context=False)

    await ing.reconcile("alice@example.com")
    await ing.reconcile("alice@example.com")

    assert fake_publisher.messages == []
    assert [name for name, _ in fake_gmail.calls].count("get_metadata") == 1
