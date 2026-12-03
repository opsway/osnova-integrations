"""The INCLUDE_BODIES switch.

One flag decides the scope, the fetch format, whether `q` is usable, and whether
content reaches the graph. These tests pin all four to the flag so the modes
cannot drift apart.
"""

from __future__ import annotations

import pytest

from google_reader.config import (
    GMAIL_METADATA_SCOPE,
    GMAIL_READONLY_SCOPE,
    Settings,
)

BASE = dict(
    identity_project_id="p",
    reader_sa_email="r@p.iam.gserviceaccount.com",
    topic_project_id="g",
    gmail_push_topic="projects/p/topics/t",
    workspace_domain="example.com",
    directory_admin_email="a@example.com",
)


def make(**over) -> Settings:
    return Settings(**{**BASE, **over})


def test_metadata_mode_is_the_default():
    """Body access must be opt-in, never inherited from a forgotten env var."""
    s = make()
    assert s.include_bodies is False
    assert s.gmail_scope == GMAIL_METADATA_SCOPE
    assert s.message_format == "metadata"
    assert s.supports_search_query is False


def test_body_mode_switches_scope_format_and_query_together():
    s = make(include_bodies=True)
    assert s.gmail_scope == GMAIL_READONLY_SCOPE
    assert s.message_format == "full"
    assert s.supports_search_query is True


def test_never_requests_full_mailbox_scope():
    """https://mail.google.com/ grants delete. It must never appear."""
    for flag in (True, False):
        assert make(include_bodies=flag).gmail_scope != "https://mail.google.com/"
        assert "modify" not in make(include_bodies=flag).gmail_scope


@pytest.mark.parametrize("flag", [True, False])
def test_metadata_format_never_pairs_with_readonly_confusion(flag):
    """format=full under gmail.metadata is rejected by Google — never emit it."""
    s = make(include_bodies=flag)
    if s.message_format == "full":
        assert s.gmail_scope == GMAIL_READONLY_SCOPE
    else:
        assert s.gmail_scope == GMAIL_METADATA_SCOPE


async def test_q_is_dropped_when_scope_forbids_it(fake_gmail, fake_state, settings):
    """Passing q under gmail.metadata would make every recovery a hard failure."""
    from google_reader.ingest import Ingestor
    from google_reader.state import MailboxState

    settings.include_bodies = False
    ing = Ingestor(fake_gmail, fake_state, _NullPublisher(), settings)
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="1")
    fake_gmail.list_pages = [[]]

    await ing.reconcile("a@example.com")

    assert getattr(fake_gmail, "last_q", None) is None


async def test_q_is_used_when_bodies_enabled(fake_gmail, fake_state, settings):
    """With readonly available, bound the listing by date instead of walking ids."""
    from google_reader.ingest import Ingestor
    from google_reader.state import MailboxState

    settings.include_bodies = True
    ing = Ingestor(fake_gmail, fake_state, _NullPublisher(), settings)
    fake_state.docs["a@example.com"] = MailboxState(email="a@example.com", history_id="1")
    fake_gmail.list_pages = [[]]

    await ing.reconcile("a@example.com")

    assert getattr(fake_gmail, "last_q", None) is not None
    assert fake_gmail.last_q.startswith("after:")


class _NullPublisher:
    async def publish_messages(self, records):
        return len(records)

