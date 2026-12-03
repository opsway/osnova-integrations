"""Allowlist scoping — the fail-closed direction.

With a denylist, forgetting an entry means a mailbox is read that should not be.
With an allowlist, forgetting an entry means one fewer mailbox is read. These
tests pin that asymmetry, because it is the only boundary left: domain-wide
delegation cannot be scoped to an OU, so Google withholds nothing.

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


# -- mode selection ---------------------------------------------------------


def test_no_allowlist_falls_back_to_ou_model():
    """Backward compatible: empty allowlist means OU scoping still governs."""
    s = make(excluded_org_units="/Excluded")
    assert s.allowlist_mode is False
    assert s.is_monitored("anyone@example.com") is True
    assert s.is_out_of_scope("anyone@example.com", "/Engineering") is False
    assert s.is_out_of_scope("anyone@example.com", "/Excluded") is True


def test_allowlist_mode_engages_when_populated():
    s = make(monitored_mailboxes="a@example.com")
    assert s.allowlist_mode is True


# -- the whole domain --------------------------------------------


def test_star_reads_the_whole_domain_new_accounts_included():
    s = make(monitored_mailboxes="*")
    assert s.whole_domain is True
    assert s.allowlist_mode is False
    assert s.is_out_of_scope("newhire@example.com", "/Engineering") is False


def test_star_still_yields_to_both_vetoes():
    s = make(
        monitored_mailboxes="*",
        excluded_mailboxes="tacc@example.com",
        excluded_org_units="/Excluded,/Shared",
    )
    assert s.is_out_of_scope("tacc@example.com", "/Engineering") is True
    assert s.is_out_of_scope("hr@example.com", "/Shared") is True
    assert s.is_out_of_scope("optout@example.com", "/Excluded/Team") is True


def test_star_beside_addresses_is_refused():
    """One of the two was a mistake; guessing which is how mail gets read."""
    with pytest.raises(ValueError):
        make(monitored_mailboxes="*,a@example.com")


# -- the fail-closed property ----------------------------------------------


def test_unlisted_mailbox_is_out_of_scope_by_default():
    """The whole point. Anyone not named is not read."""
    s = make(monitored_mailboxes="a@example.com,b@example.com")

    assert s.is_out_of_scope("a@example.com", "/Engineering") is False
    assert s.is_out_of_scope("stranger@example.com", "/Engineering") is True


def test_new_hire_is_not_monitored_until_explicitly_added():
    """A denylist would pick them up automatically. An allowlist must not."""
    s = make(monitored_mailboxes="existing@example.com")

    # Brand-new account, ordinary OU, nothing excluded about them.
    assert s.is_out_of_scope("newhire@example.com", "/Engineering") is True


def test_allowlist_ignores_org_unit_entirely():
    """Being in a monitored-looking OU grants nothing without an entry."""
    s = make(monitored_mailboxes="a@example.com", excluded_org_units="/Excluded")

    assert s.is_out_of_scope("b@example.com", "/") is True
    assert s.is_out_of_scope("b@example.com", "/Engineering") is True


# -- deny beats allow ------------------------------------------------------


def test_exclusion_vetoes_an_allowlist_entry():
    """A mistaken allowlist entry must not resurrect an opted-out mailbox."""
    s = make(
        monitored_mailboxes="a@example.com,optout@example.com",
        excluded_mailboxes="optout@example.com",
    )

    assert s.is_out_of_scope("a@example.com", "/Engineering") is False
    assert s.is_out_of_scope("optout@example.com", "/Engineering") is True


def test_excluded_ou_vetoes_an_allowlist_entry():
    s = make(
        monitored_mailboxes="hr@example.com",
        excluded_org_units="/Excluded",
    )
    assert s.is_out_of_scope("hr@example.com", "/Excluded") is True


# -- parsing ---------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,email,monitored",
    [
        ("A@Example.com", "a@example.com", True),
        (" a@example.com , b@example.com ", "b@example.com", True),
        ("a@example.com", "b@example.com", False),
    ],
)
def test_allowlist_parsing(raw, email, monitored):
    assert make(monitored_mailboxes=raw).is_monitored(email) is monitored


# -- enforcement -----------------------------------------------------------


async def test_unlisted_mailbox_is_never_contacted(fake_gmail, fake_state, settings):
    """Must short-circuit before any Gmail call."""
    from google_reader.ingest import Ingestor

    settings.monitored_mailboxes = "allowed@example.com"
    ing = Ingestor(fake_gmail, fake_state, _NullPublisher(), settings)
    fake_state.docs["stranger@example.com"] = MailboxState(
        email="stranger@example.com", history_id="5", org_unit_path="/Engineering"
    )

    result = await ing.sync_mailbox("stranger@example.com")

    assert result.skipped == "not on allowlist"
    assert fake_gmail.calls == [], "an unlisted mailbox was contacted"
    assert fake_state.docs["stranger@example.com"].status == "excluded"


async def test_listed_mailbox_still_syncs(fake_gmail, fake_state, settings):
    """Sanity: the allowlist must not block the people it names."""
    from google_reader.gmail import HistoryPage
    from google_reader.ingest import Ingestor

    from .conftest import make_raw

    settings.monitored_mailboxes = "allowed@example.com"
    pub = _NullPublisher()
    ing = Ingestor(fake_gmail, fake_state, pub, settings)
    fake_state.docs["allowed@example.com"] = MailboxState(
        email="allowed@example.com", history_id="10", org_unit_path="/Engineering"
    )
    fake_gmail.messages = {"m1": make_raw("m1")}
    fake_gmail.history_pages = [
        HistoryPage(added=[{"id": "m1"}], next_page_token=None, history_id="11")
    ]

    result = await ing.sync_mailbox("allowed@example.com")

    assert result.ingested == 1


async def test_watch_renewal_skips_unlisted(fake_gmail, fake_state, settings):
    from google_reader import watch

    settings.monitored_mailboxes = "allowed@example.com"
    for addr in ("allowed@example.com", "stranger@example.com"):
        fake_state.docs[addr] = MailboxState(
            email=addr, status="active", org_unit_path="/Engineering"
        )

    await watch.renew_due(fake_gmail, fake_state, settings)

    watched = [u for op, u in fake_gmail.calls if op == "watch"]
    assert watched == ["allowed@example.com"]


class _NullPublisher:
    async def publish_messages(self, records):
        return len(records)
