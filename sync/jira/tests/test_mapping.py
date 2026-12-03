"""Mapper tests. Synthetic Jira-shaped payloads — no records from a live site."""

from __future__ import annotations

import pytest

from jira_sync.config import Settings
from jira_sync.ingest import ISSUE_FIELDS, project_version, to_issue, to_project
from jira_sync.models import field_of, opt_str


@pytest.fixture
def s() -> Settings:
    return Settings(jira_url="https://example.atlassian.net", jira_user="a@b.c", jira_api_key="t")


def issue(**fields) -> dict:
    base = {"summary": "Fix the thing", "project": {"key": "ABC", "id": "1"}}
    return {"id": "10042", "key": "ABC-123", "fields": {**base, **fields}}


class TestJiraNulls:
    """Jira returns `null` for an unset object field rather than omitting it."""

    def test_field_of_survives_an_explicit_null(self):
        # `fields.get("priority", {})` returns None here, and None["name"] raises
        # mid-ingest. This is the guard for that.
        assert field_of({"priority": None}, "priority") is None

    def test_field_of_reads_the_nested_name(self):
        assert field_of({"status": {"name": "Done"}}, "status") == "Done"

    @pytest.mark.parametrize("v", [None, "", "   ", 0, [], {}])
    def test_opt_str_empties_become_none(self, v):
        assert opt_str(v) is None


class TestIssue:
    def test_identity_and_structure(self, s):
        i = to_issue(s, issue(status={"name": "In Progress",
                                     "statusCategory": {"name": "In Progress"}},
                              issuetype={"name": "Bug"}, priority={"name": "High"},
                              labels=["backend", "urgent"]))
        assert i.uid == "jira:example:issue:ABC-123"
        assert i.jira_id == "10042"
        assert i.summary == "Fix the thing"
        assert i.status == "In Progress"
        assert i.status_category == "In Progress"
        assert i.issue_type == "Bug"
        assert i.labels == ["backend", "urgent"]
        assert i.project_uid == "jira:example:project:ABC"

    def test_the_assignee_is_a_uid_not_a_name(self, s):
        # An actor is an edge to an `:Account`; the name and email live
        # on that account once. A copy here would be a second source of truth.
        i = to_issue(s, issue(assignee={"accountId": "557058:abc",
                                        "emailAddress": "shill@example.com",
                                        "displayName": "Steve Hill"}))
        assert i.assignee_uid == "jira:example:account:557058:abc"
        fields = i.model_dump()
        for gone in ("assignee_email", "assignee_name", "assignee_account_id"):
            assert gone not in fields, f"{gone} is still carried on the issue"

    def test_a_hidden_email_still_yields_an_account(self, s):
        # Jira Cloud hides emailAddress by default for accounts outside the
        # site. The accountId is always there, so the edge is always drawable —
        # which is exactly why identity does not depend on the email.
        i = to_issue(s, issue(assignee={"accountId": "557058:abc",
                                        "displayName": "Someone Else"}))
        assert i.assignee_uid == "jira:example:account:557058:abc"

    def test_unassigned_issue_maps(self, s):
        assert to_issue(s, issue(assignee=None)).assignee_uid is None

    def test_timestamps_parse_jiras_offset_spelling(self, s):
        i = to_issue(s, issue(created="2026-08-16T14:37:57.123+0000",
                              updated="2026-08-17T09:00:00.000+0000",
                              resolutiondate="2026-08-18T10:00:00.000+0000"))
        assert (i.created_at.year, i.created_at.month, i.created_at.day) == (2026, 8, 16)
        assert i.resolved_at is not None

    def test_unresolved_issue_has_no_resolution_date(self, s):
        assert to_issue(s, issue(resolutiondate=None)).resolved_at is None

    def test_the_description_is_neither_fetched_nor_carried(self, s):
        # It was fetched only to be embedded for the graph's search; with the
        # graph retired nothing reads it, and the record never
        # carried it.
        i = to_issue(s, issue(description={"type": "doc", "content": ["secret"]}))
        dumped = i.model_dump()
        assert "description" not in dumped
        assert not any("secret" in str(v) for v in dumped.values())
        assert "description" not in ISSUE_FIELDS

    def test_missing_summary_does_not_crash(self, s):
        assert to_issue(s, issue(summary=None)).summary == "ABC-123"

    def test_subtask_carries_its_parent_key(self, s):
        assert to_issue(s, issue(parent={"key": "ABC-1"})).parent_key == "ABC-1"


class TestProject:
    def test_maps_lead_and_category(self, s):
        p = to_project(s, {"id": "1", "key": "ABC", "name": "Atlas",
                           "projectTypeKey": "software",
                           "projectCategory": {"name": "Delivery"},
                           "lead": {"accountId": "5:x", "displayName": "Lead Person"}})
        assert p.uid == "jira:example:project:ABC"
        assert p.name == "Atlas"
        assert p.category == "Delivery"
        assert p.lead_account_id == "5:x"

    def test_nameless_project_falls_back_to_its_key(self, s):
        assert to_project(s, {"id": "1", "key": "ABC"}).name == "ABC"


class TestProjectVersion:
    """A project has no `updated` field, so its version is a digest."""

    ROW = {"id": "1", "key": "ABC", "name": "Atlas", "projectTypeKey": "software",
           "lead": {"accountId": "5:x", "displayName": "Lead"}}

    def test_stable_across_calls(self):
        assert project_version(self.ROW) == project_version(dict(self.ROW))

    def test_changes_when_a_stored_field_changes(self):
        assert project_version(self.ROW) != project_version({**self.ROW, "name": "Atlas II"})

    def test_ignores_fields_this_sync_does_not_store(self):
        # Avatar URLs carry rotating query strings and `self` links are
        # per-request. Hashing the whole response marks every project changed
        # on every run.
        noisy = {**self.ROW, "avatarUrls": {"48x48": "https://x/a?token=9f2"},
                 "self": "https://x/rest/api/3/project/1?expand=lead"}
        assert project_version(noisy) == project_version(self.ROW)


class TestJqlIsAlwaysBounded:
    """Jira Cloud refuses an unbounded query on the search endpoint.

    This was found by running against a real site, not by these tests: the
    original `jql_for` emitted a bare `ORDER BY key ASC` whenever no projects
    were configured, which reads like "everything" and is in fact a 400 —

        Unbounded JQL queries are not allowed here.

    An empty scope is not "everything", and the failure is total rather than
    partial, so it is worth asserting rather than trusting.
    """

    def test_names_the_projects(self):
        from jira_sync.ingest import jql_for
        assert jql_for(["ABC"]) == 'project IN ("ABC") ORDER BY key ASC'

    def test_an_empty_scope_is_refused_not_silently_widened(self):
        from jira_sync.ingest import jql_for
        with pytest.raises(ValueError, match="at least one project"):
            jql_for([])

    def test_keys_are_ordered_so_the_query_is_stable(self):
        # A query that differs run to run is a cache miss and an unreadable diff
        # in the logs, for no gain.
        from jira_sync.ingest import jql_for
        assert jql_for(["B", "A"]) == jql_for(["A", "B"])

    def test_ordering_clause_survives_an_extra_restriction(self):
        from jira_sync.ingest import jql_for
        q = jql_for(["ABC"], "assignee IS NOT EMPTY")
        assert q.endswith("ORDER BY key ASC") and "assignee IS NOT EMPTY" in q

    def test_the_scope_is_chunked_below_jqls_length_ceiling(self):
        from jira_sync.ingest import PROJECTS_PER_QUERY, _chunks
        batches = list(_chunks([f"P{i}" for i in range(120)], PROJECTS_PER_QUERY))
        assert [len(b) for b in batches] == [50, 50, 20]


def comment(**kw) -> dict:
    base = {"id": "10234", "created": "2026-02-01T09:00:00.000+0000",
            "updated": "2026-02-01T09:00:00.000+0000",
            "author": {"accountId": "5:a", "emailAddress": "a@example.com",
                       "displayName": "Ann Author"},
            "body": {"type": "doc", "content": ["the prose we do not keep"]}}
    return {**base, **kw}


class TestComments:
    def test_participation_is_kept_and_the_body_is_not(self, s):
        from jira_sync.ingest import to_comments
        c = to_comments(s, "ABC-1", [comment()])[0]
        assert c.author_uid == "jira:example:account:5:a"
        assert c.issue_uid == "jira:example:issue:ABC-1"
        # The one field that must never arrive.
        assert "body" not in c.model_dump() and "text" not in c.model_dump()
        # And no actor strings — the account holds those.
        for gone in ("author_email", "author_name", "author_account_id"):
            assert gone not in c.model_dump()

    def test_uid_carries_the_issue_so_deletions_are_computable(self, s):
        # A uid of the bare comment id would make "which of this issue's
        # comments has Jira dropped" unanswerable without reading every node.
        from jira_sync.ingest import to_comments
        c = to_comments(s, "ABC-1", [comment()])[0]
        assert c.uid == "jira:example:comment:ABC-1:10234"
        assert c.uid.startswith(s.uid("comment", "ABC-1:"))

    def test_the_editor_is_no_longer_carried_at_all(self, s):
        # `updateAuthor` was a string property and is retired with the rest. If
        # "who last touched this" turns out to matter it is a relation of its
        # own, not a name copied onto every comment.
        from jira_sync.ingest import to_comments
        c = to_comments(s, "ABC-1", [comment(
            updateAuthor={"accountId": "5:b", "displayName": "Ed Editor"})])[0]
        fields = c.model_dump()
        assert "editor_name" not in fields and "editor_account_id" not in fields
        assert c.author_uid == "jira:example:account:5:a"

    def test_a_restricted_comment_is_flagged_not_dropped(self, s):
        # Its existence is a fact. The flag lets a reader tell "no discussion"
        # from "discussion I cannot see".
        from jira_sync.ingest import to_comments
        assert to_comments(s, "ABC-1", [comment(visibility={"type": "role"})])[0].restricted
        assert not to_comments(s, "ABC-1", [comment()])[0].restricted

    def test_a_comment_says_whom_it_mentions_but_a_restricted_one_does_not(self, s):
        # Whom it asks is participation; a restricted comment's content isn't ours.
        from jira_sync.ingest import to_comments
        body = {"type": "doc", "content": [{"type": "paragraph", "content": [
            {"type": "mention", "attrs": {"id": "5:b", "text": "@Bea"}},
            {"type": "text", "text": " please estimate"}]}]}
        c = to_comments(s, "ABC-1", [comment(body=body)])[0]
        assert c.mentioned_uids == ["jira:example:account:5:b"]
        assert to_comments(s, "ABC-1", [comment()])[0].mentioned_uids == []
        hidden = to_comments(s, "ABC-1", [comment(body=body, visibility={"type": "role"})])[0]
        assert hidden.mentioned_uids == []

    def test_a_comment_with_no_id_is_skipped_not_guessed(self, s):
        from jira_sync.ingest import to_comments
        assert to_comments(s, "ABC-1", [comment(id=None)]) == []

    def test_anonymous_author_does_not_crash(self, s):
        from jira_sync.ingest import to_comments
        assert to_comments(s, "ABC-1", [comment(author=None)])[0].author_uid is None


class TestCommentTruncation:
    """Jira returns the first page inline and reports the true total."""

    def test_a_full_set_is_not_flagged(self):
        from jira_sync.ingest import comment_payload
        got, truncated = comment_payload(
            {"fields": {"comment": {"comments": [{"id": "1"}], "total": 1}}})
        assert len(got) == 1 and not truncated

    def test_a_truncated_set_is_flagged_for_a_second_call(self):
        from jira_sync.ingest import comment_payload
        _, truncated = comment_payload(
            {"fields": {"comment": {"comments": [{"id": "1"}], "total": 40}}})
        assert truncated

    def test_no_comment_field_is_empty_not_an_error(self):
        from jira_sync.ingest import comment_payload
        assert comment_payload({"fields": {}}) == ([], False)

    def test_a_missing_total_falls_back_to_what_arrived(self):
        from jira_sync.ingest import comment_payload
        got, truncated = comment_payload({"fields": {"comment": {"comments": [{"id": "1"}]}}})
        assert len(got) == 1 and not truncated


class TestProjectVersionIsWritten:
    """Computing the digest is half of it; the graph has to hold it too.

    Found running against a live site: every hourly run reported every project
    changed. `to_project` computed a version and never carried it, so the graph
    stored null, and null never equals a digest. Nothing failed — the projects
    were simply rewritten forever, which looks identical to working.
    """

    def test_the_record_carries_its_digest(self, s):
        from jira_sync.ingest import project_version
        row = {"id": "1", "key": "ABC", "name": "Atlas"}
        assert to_project(s, row).version == project_version(row)

    def test_a_round_trip_reports_unchanged(self, s):
        # The property that matters: source digest == stored version, so the
        # next run's diff is empty rather than 59 records wide.
        from jira_sync.ingest import project_version
        from jira_sync.reconcile import compare
        row = {"id": "1", "key": "ABC", "name": "Atlas"}
        p = to_project(s, row)
        source = {p.uid: ("project", "ABC", project_version(row))}
        held = [{"uid": p.uid, "version": p.version, "label": "Project", "deleted": False}]
        assert compare(source, held).is_empty()


class TestTheTopicCarriesTheBody:
    """The topic carries a comment's text, the graph doesn't."""

    def test_a_comment_envelope_carries_its_text_beside_the_record(self, s):
        from jira_sync.ingest import comment_text, to_comments
        c = to_comments(s, "ABC-1", [comment()])[0]
        assert comment_text(c, "This is blocking our go-live.") == "This is blocking our go-live."
        assert "text" not in c.model_dump() and "body" not in c.model_dump()

    def test_a_restricted_comment_publishes_no_text(self, s):
        from jira_sync.ingest import comment_text, to_comments
        c = to_comments(s, "ABC-1", [comment(visibility={"type": "role"})])[0]
        assert comment_text(c, "internal only") is None

    def test_an_empty_comment_publishes_none(self, s):
        from jira_sync.ingest import comment_text, to_comments
        assert comment_text(to_comments(s, "ABC-1", [comment()])[0], "   ") is None

    def test_the_record_carries_no_text_only_the_envelope_does(self, s):
        from jira_sync.ingest import comment_text, to_comments
        from jira_sync.models import Envelope

        c = to_comments(s, "ABC-1", [comment()])[0]
        env = Envelope(instance="opsway", kind="comment", uid=c.uid,
                       observed_at="2026-10-29T12:00:00+00:00", reader_version="t",
                       record=c.model_dump(mode="json"), text=comment_text(c, "the words"))
        assert env.model_dump()["text"] == "the words"
        assert "the words" not in str(env.record)

    def test_a_comment_envelope_names_its_issue_beside_the_record(self, s):
        # The issue's summary rides beside the record for the topic's subscribers
        # to label the issue by; the comment record itself stays summary-free.
        from jira_sync.ingest import to_comments
        from jira_sync.models import Envelope

        c = to_comments(s, "ABC-1", [comment()])[0]
        assert "issue_summary" not in c.model_dump()
        env = Envelope(instance="opsway", kind="comment", uid=c.uid,
                       observed_at="2026-10-29T12:00:00+00:00", reader_version="t",
                       record=c.model_dump(mode="json"), issue_summary="Payment fails on retry")
        assert env.model_dump()["issue_summary"] == "Payment fails on retry"
        assert "Payment fails on retry" not in str(env.record)

    def test_other_envelopes_carry_no_issue_summary(self, s):
        from jira_sync.models import Envelope
        i = to_issue(s, issue())
        env = Envelope(instance="opsway", kind="issue", uid=i.uid,
                       observed_at="2026-10-29T12:00:00+00:00", reader_version="t",
                       record=i.model_dump(mode="json"))
        assert env.issue_summary is None

    def test_the_due_date_is_published(self, s):
        assert to_issue(s, issue(duedate="2026-11-05")).due_date == "2026-11-05"
        assert to_issue(s, issue()).due_date is None
        assert "duedate" in ISSUE_FIELDS
