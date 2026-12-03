"""Both exclusion layers, and the chicken-and-egg they exist to solve.

The trap this guards: DIRECTORY_ADMIN_EMAIL must stay inside the access grant, or
the Directory read fails and *nothing* is discovered for anyone. So that account
cannot be excluded at the Google layer — it has to be excluded here, by address.

"""

from __future__ import annotations

import pytest

from google_reader.config import Settings
from google_reader.state import MailboxState

BASE = dict(
    identity_project_id="p",
    reader_sa_email="r@p.iam.gserviceaccount.com",
    topic_project_id="g",
    gmail_push_topic="projects/p/topics/t",
    workspace_domain="example.com",
    directory_admin_email="jdoe@example.com",
)


def make(**over) -> Settings:
    return Settings(**{**BASE, **over})


# -- per-mailbox exclusion --------------------------------------------------


def test_excluded_mailbox_matches_case_insensitively():
    s = make(excluded_mailboxes="Jdoe@Example.com")
    assert s.is_excluded_mailbox("jdoe@example.com")
    assert s.is_excluded_mailbox("JDOE@EXAMPLE.COM")


def test_excluded_mailbox_list_is_comma_separated_and_trimmed():
    s = make(excluded_mailboxes=" a@example.com , b@example.com ")
    assert s.is_excluded_mailbox("a@example.com")
    assert s.is_excluded_mailbox("b@example.com")
    assert not s.is_excluded_mailbox("c@example.com")


def test_empty_setting_excludes_nobody():
    s = make(excluded_mailboxes="")
    assert not s.is_excluded_mailbox("anyone@example.com")
    assert s.excluded_mailbox_set == set()


# -- the directory-admin case ----------------------------------------------


def test_directory_admin_can_be_excluded_by_address_while_ou_stays_in_scope():
    """The whole point: readable to the Directory API, unreadable as a mailbox.

    The admin's OU must NOT be excluded (or the Google grant is withheld and the
    Directory read dies), yet their mail must still never be read.
    """
    s = make(
        excluded_org_units="/Excluded",
        excluded_mailboxes="jdoe@example.com",
    )

    # Their OU is not excluded, so the Directory token can still be minted.
    assert not s.is_excluded("/Executive")
    # But the mailbox itself is out of scope.
    assert s.is_out_of_scope("jdoe@example.com", "/Executive")
    # And a colleague in the same OU is unaffected.
    assert not s.is_out_of_scope("someone@example.com", "/Executive")


# -- combined check --------------------------------------------------------


@pytest.mark.parametrize(
    "email,ou,expected",
    [
        ("a@example.com", "/Engineering", False),
        ("a@example.com", "/Excluded", True),
        ("a@example.com", "/Excluded/Contractors", True),
        ("excluded@example.com", "/Engineering", True),
        ("excluded@example.com", "/Excluded", True),
        ("a@example.com", None, False),
    ],
)
def test_is_out_of_scope_covers_both_layers(email, ou, expected):
    s = make(
        excluded_org_units="/Excluded",
        excluded_mailboxes="excluded@example.com",
    )
    assert s.is_out_of_scope(email, ou) is expected


# -- enforcement -----------------------------------------------------------


async def test_excluded_mailbox_is_never_contacted(fake_gmail, fake_state, settings):
    """Must short-circuit before any Gmail call, same as the OU exclusion."""
    from google_reader.ingest import Ingestor

    settings.excluded_mailboxes = "jdoe@example.com"
    ing = Ingestor(fake_gmail, fake_state, _NullPublisher(), settings)
    fake_state.docs["jdoe@example.com"] = MailboxState(
        email="jdoe@example.com", history_id="5", org_unit_path="/Executive"
    )

    result = await ing.sync_mailbox("jdoe@example.com")

    assert result.skipped == "excluded mailbox"
    assert fake_gmail.calls == [], "an excluded mailbox was contacted anyway"
    assert fake_state.docs["jdoe@example.com"].status == "excluded"


async def test_watch_renewal_skips_excluded_mailboxes(fake_gmail, fake_state, settings):
    """Renewing a watch on an excluded mailbox would resume delivery for it."""
    from google_reader import watch

    settings.excluded_mailboxes = "jdoe@example.com"
    fake_state.docs["jdoe@example.com"] = MailboxState(
        email="jdoe@example.com", status="active", org_unit_path="/Executive"
    )
    fake_state.docs["ok@example.com"] = MailboxState(
        email="ok@example.com", status="active", org_unit_path="/Engineering"
    )

    summary = await watch.renew_due(fake_gmail, fake_state, settings)

    watched = [u for op, u in fake_gmail.calls if op == "watch"]
    assert watched == ["ok@example.com"]
    assert summary["due"] == 1


class _NullPublisher:
    async def publish_messages(self, records):
        return len(records)

