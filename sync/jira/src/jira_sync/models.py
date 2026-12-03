"""The normalized records that leave this sync.

This is the complete set of fields the context graph ever receives from Jira.

Keep it narrow, for the same reason the Odoo sync does. An issue's `description`
and its comments are prose with an authoritative home in Jira: Mycelium holds
the fact that the issue exists, who it is on and what it belongs to, and points
at Jira for what it says. Carrying the prose would also drag
in every attachment and rendered ADF node, none of which any join needs; of a
comment's mentions only the accounts are kept, as uids.

What *is* carried is identity and structure — the fields another source is
resolved against, plus the foreign keys that become edges.

One field is deliberately captured but never asserted: the assignee's email.
Jira states which *account* an issue is on; it does not state that the account
is the Odoo person with the same address. Equating them is an inference, so it
travels as a property for an agent to propose on, not as an edge this sync
writes.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


def opt_str(value: object) -> str | None:
    """Jira omits empty fields, and returns null rather than '' when it does not."""
    if isinstance(value, str):
        return value.strip() or None
    return None


def field_of(fields: dict, name: str, key: str = "name") -> str | None:
    """A nested Jira field's display value: `{"status": {"name": "Done"}}`.

    Jira returns `null` for an unset object field rather than omitting it, so
    `fields.get("priority", {})` is not enough — the get succeeds and returns
    None, and `None[...]` raises mid-ingest.
    """
    node = fields.get(name)
    return opt_str(node.get(key)) if isinstance(node, dict) else None


class JiraRecord(BaseModel):
    """Fields every record carries, whatever its type."""

    uid: str
    jira_id: str
    key: str
    site: str

    # Jira's own timestamps. Valid time, never sync time.
    created_at: datetime | None = None
    updated_at: datetime | None = None


class Project(JiraRecord):
    """`/rest/api/3/project` — a Jira project, which is not an Odoo project.

    They frequently correspond, and the correspondence is exactly the kind of
    claim this sync must not make: one delivery project can span several Jira
    projects, and a Jira project can outlive the engagement that named it. The
    link is a proposal.
    """

    name: str
    # A Jira project has no modification timestamp, so its version is a digest
    # of the fields this sync stores. It has to be *written* as well as
    # computed: the next run compares the source's digest against what the graph
    # holds, and a project stored with no version at all is stale forever —
    # which is exactly what happened, silently, for every project every hour.
    version: str | None = None
    project_type: str | None = None
    category: str | None = None
    lead_account_id: str | None = None
    lead_email: str | None = None
    lead_name: str | None = None


class Issue(JiraRecord):
    """`/rest/api/3/issue` — one issue, without its prose."""

    summary: str
    status: str | None = None
    # Jira's own three-bucket rollup (To Do / In Progress / Done). Carried
    # because every site renames its statuses and this is the only field that
    # means the same thing across two of them.
    status_category: str | None = None
    issue_type: str | None = None
    priority: str | None = None
    resolved_at: datetime | None = None

    project_key: str | None = None
    project_uid: str | None = None
    parent_key: str | None = None
    # The parent as a uid, so the hierarchy is drawable. Covers a sub-task's task
    # and a story's epic alike: Jira models both with the same `parent` field, and
    # an Epic is simply an Issue whose type says Epic.
    parent_uid: str | None = None
    # Issue links, already resolved to uids. Only the *outward* half of each link
    # is carried: Jira records every link twice, once on each issue, so taking
    # both would write every edge twice and disagree with itself about direction.
    blocks: list[str] = Field(default_factory=list)
    relates_to: list[str] = Field(default_factory=list)

    # Actors are uids, not strings. The name and email live on the `:Account`
    # node those uids point at, once each, and nowhere else — a copy on every
    # issue is a second source of truth that drifts, and the thing that tempts
    # the next person into joining on an email instead of following the edge.
    assignee_uid: str | None = None
    reporter_uid: str | None = None

    labels: list[str] = Field(default_factory=list)
    # The due date as Jira states it (YYYY-MM-DD). Published for the topic's
    # subscribers.
    due_date: str | None = None


class Comment(JiraRecord):
    """One comment, without what it says, but whom it asks.

    The body is prose with a home in Jira, and carrying it would drag in every
    attachment and rendered ADF node. What is kept is participation: who said
    something on which issue, to whom (the accounts it mentions), and when.
    That is the signal a context graph needs — an issue's assignee is who it
    was given to, and its commenters are who actually engaged with it, which is
    frequently not the same set.

    `key` is the issue's key, not the comment's: Jira gives a comment only a
    numeric id, and an id with no context is not addressable by a human.
    """

    issue_key: str
    issue_uid: str
    author_uid: str | None = None
    # Comments can be restricted to a project role or group. A restricted
    # comment's existence is still a fact; flagging it lets a reader tell "no
    # discussion" from "discussion I cannot see".
    restricted: bool = False
    # Whom it asks: the accounts its body mentions, in order. Empty
    # for a restricted comment, whose content is not everyone's to read.
    mentioned_uids: list[str] = []


class Change(JiraRecord):
    """One field of one changelog entry on an issue: who changed what to whom.

    The issue's record says who it is assigned to now and what status it is in;
    this says that it was reassigned or moved, by whom, from what and when, which
    no snapshot can tell. The assignee and the status (`CHANGE_FIELDS`).
    `jira_id` is the history's id and `key` its issue's. A change is
    history, not state: published once, when its issue is next fetched after it,
    and never remembered or diffed.
    """

    issue_key: str
    issue_uid: str
    field: str
    author_uid: str | None = None
    # A reassignment's ends: the accounts it moved between.
    from_uid: str | None = None
    to_uid: str | None = None
    # A status change's ends: the statuses, named as Jira shows them. None for a
    # reassignment, whose ends are accounts.
    from_value: str | None = None
    to_value: str | None = None


class Account(JiraRecord):
    """An actor as Jira knows it, which is not a person.

    Jira states that issue AC-1 is assigned to account `557058:abc`. It does not
    state that the account is the human an Odoo employee record describes, and
    this sync does not either — that link is one `SAME_AS` per account, proposed
    by an agent and judged once by somebody.

    The gain is not only correctness. Activity hangs off a few accounts instead of
    off every person, so the identity spine keeps the handful of edges the org
    chart implies while the authorships and assignments live where high degree
    is expected. And a wrong identity call is one edge to fix, not thousands.

    `key` is the accountId: Jira gives an account no other stable handle, and the
    display name changes when somebody marries.
    """

    display_name: str | None = None
    email: str | None = None
    # Jira reports `accountType` — `atlassian` for a person, `app` for a bot or
    # integration. Carried because a bot with thousands of comments is not a colleague,
    # and the actor-finder should not spend a judgement trying to make it one.
    account_type: str | None = None
    active: bool = True


class Envelope(BaseModel):
    """What is published, one message per record.

    `kind` is the sync's word for what it found. Consumers (osnova-connector,
    for OSNOVA's Mind) read the record.
    """

    source: str = "jira"
    instance: str
    # The record is gone from Jira. `record` is empty because there is nothing
    # left to read. A disappearance becomes a tombstone, never a removal.
    deleted: bool = False
    kind: str  # project | issue | comment | change | account
    uid: str
    # When this sync observed it. Assertion time; the record's own timestamps
    # are valid time and travel inside `record`.
    observed_at: datetime
    reader_version: str
    record: dict
    # A comment's text, for the topic's subscribers (OSNOVA's Mind reads what was
    # said). None for restricted
    # comments, whose text is not everyone's to read, and for every other kind.
    text: str | None = None
    # A comment's issue's summary as it is now, for the topic's subscribers to name
    # the issue by (OSNOVA's Mind keeps it as the issue's latest label, so a rename
    # reaches every comment). None for every other
    # kind and for a deleted comment. A change carries it too, for the same reason.
    issue_summary: str | None = None
    # A comment's and a change's issue's labels as they are now, so a
    # subscriber can tell whose ticket it is without the issue's own envelope:
    # osnova-connector sends OSNOVA support tickets (`osnova-<instance>`) to the
    # client's own Mind. None for every other kind, for a deleted
    # comment, and for an issue without labels.
    issue_labels: list[str] | None = None
    # Who the record's actors are, for the topic's subscribers: account uid → `name`
    # and `email`, each only when Jira gives it. On an issue its assignee
    # and reporter, on a comment its author and the accounts it mentions (a name
    # only, the mention's, for an account the run knows from nothing else),
    # on a change its author and the
    # accounts it moved between (a name only, from the changelog, for an account
    # the issue no longer names). Beside the record, never in it: the
    # record keeps actors as uids, and OSNOVA's Mind names a person by
    # address, which is how mail, calendar, Grain and GitHub already name them.
    # None when no actor is known, and for every other kind.
    people: dict[str, dict[str, str]] | None = None
