"""Label names travel with the record.

A user label's id is per mailbox: "Label_12" in Anna's mailbox is not
"Label_12" in Peter's, so a consumer can't act on it. The name is what the
owner chose. The one consumer that needs it today is OSNOVA's Mind: a thread
labelled "Private" (or anything under "Private/") never enters it.
"""

from __future__ import annotations

from .conftest import make_raw


async def test_user_labels_are_published_by_name(ingestor, fake_gmail, fake_publisher):
    fake_gmail.labels = {"Label_7": "Private", "Label_9": "Clients/Acme"}
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1, labels=["INBOX", "Label_7", "Label_9"])}
    fake_gmail.list_pages = [["m1"]]

    await ingestor.reconcile("alice@example.com")

    [record] = fake_publisher.messages
    assert record.label_ids == ["INBOX", "Label_7", "Label_9"]
    assert record.label_names == ["INBOX", "Private", "Clients/Acme"]


async def test_system_labels_cost_no_call(ingestor, fake_gmail, fake_publisher):
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1, labels=["INBOX", "CATEGORY_PERSONAL"])}
    fake_gmail.list_pages = [["m1"]]

    await ingestor.reconcile("alice@example.com")

    assert fake_publisher.messages[0].label_names == ["INBOX", "CATEGORY_PERSONAL"]
    assert fake_gmail.first_index("list_labels") == -1


async def test_a_mailbox_labels_are_fetched_once_while_fresh(ingestor, fake_gmail, fake_publisher):
    fake_gmail.labels = {"Label_7": "Private/Health"}
    fake_gmail.messages = {
        "m1": make_raw("m1", days_ago=1, labels=["Label_7"]),
        "m2": make_raw("m2", days_ago=1, labels=["Label_7"], subject="again"),
    }
    fake_gmail.list_pages = [["m1"], ["m2"]]

    await ingestor.reconcile("alice@example.com")

    fetched = [c for c in fake_gmail.calls if c[0] == "list_labels"]
    assert fetched == [("list_labels", "alice@example.com")]
    assert {tuple(r.label_names) for r in fake_publisher.messages} == {("Private/Health",)}


async def test_a_label_made_since_the_cache_is_fetched_at_once(
    ingestor, fake_gmail, fake_publisher
):
    fake_gmail.labels = {"Label_7": "Clients"}
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1, labels=["Label_7"])}
    fake_gmail.list_pages = [["m1"]]
    await ingestor.reconcile("alice@example.com")

    fake_gmail.labels = {"Label_7": "Clients", "Label_8": "Private"}
    fake_gmail.messages = {"m2": make_raw("m2", days_ago=1, labels=["Label_8"])}
    fake_gmail.list_pages = [["m2"]]
    await ingestor.reconcile("alice@example.com")

    assert fake_publisher.messages[-1].label_names == ["Private"]


async def test_no_names_no_record(ingestor, fake_gmail, fake_publisher):
    """If the names can't be had, the message isn't published now (the next
    reconcile retries it), rather than going out without its Private label."""

    async def broken(user: str) -> dict[str, str]:
        raise RuntimeError("labels.list failed")

    fake_gmail.list_labels = broken  # type: ignore[method-assign]
    fake_gmail.messages = {"m1": make_raw("m1", days_ago=1, labels=["Label_7"])}
    fake_gmail.list_pages = [["m1"]]

    await ingestor.reconcile("alice@example.com")

    assert fake_publisher.messages == []
