"""`run` against its own state: no graph, no MCP, the same diff.

A fake Jira, a memory state, and a recording publisher. Synthetic payloads only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from jira_sync import ingest
from jira_sync.config import Settings
from jira_sync.state import MemoryState, decode, encode

NOW = datetime.now(UTC)


def stamp(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class FakeJira:
    """Just enough of `JiraClient` for `run`: one site, one project."""

    issues: dict[str, dict] = {}
    project = {"id": "1", "key": "ABC", "name": "Atlas"}

    def __init__(self, *_a, **_k) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def whoami(self):
        return {"displayName": "sync"}

    async def projects(self, keys=None, batch_size=100):
        return [dict(self.project)]

    async def search(self, jql, fields, batch_size=100, expand=None):
        rows = [r for k, r in sorted(self.issues.items())
                if "key IN" not in jql or f'"{k}"' in jql]
        if fields == ingest.VERSION_FIELDS:
            return [{"key": r["key"], "fields": {"updated": r["fields"]["updated"]}}
                    for r in rows]
        return rows

    async def comments(self, key, batch_size=100):
        return self.issues[key]["fields"]["comment"]["comments"]

    async def changelog(self, key, total):
        return self.issues[key]["all_histories"][-100:]


def issue(key: str, updated: str, comments: list[dict] | None = None) -> dict:
    return {"id": key.split("-")[1], "key": key, "fields": {
        "summary": f"Summary {key}", "updated": updated,
        "project": {"key": "ABC", "id": "1"},
        "comment": {"comments": comments or [], "total": len(comments or [])}}}


def comment(cid: str) -> dict:
    return {"id": cid, "body": f"text {cid}", "created": stamp(5), "updated": stamp(5),
            "author": {"accountId": "acc-1", "displayName": "A"}}


@pytest.fixture
def jira(monkeypatch):
    FakeJira.issues = {}
    monkeypatch.setattr(ingest, "JiraClient", FakeJira)
    return FakeJira


@pytest.fixture
def s() -> Settings:
    return Settings(jira_url="https://example.atlassian.net", jira_user="a@b.c",
                    jira_api_key="t", baseline_lookback_minutes=60)


class Published:
    def __init__(self):
        self.envs = []

    async def __call__(self, env):
        self.envs.append(env)

    def uids(self, kind=None):
        return [e.uid for e in self.envs if kind is None or e.kind == kind]


async def test_first_run_remembers_history_and_publishes_only_the_recent(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(60 * 24 * 30)),
                   "ABC-2": issue("ABC-2", stamp(10), [comment("100")])}
    state, pub = MemoryState(), Published()
    counts = await ingest.run(s, state, publish=pub)

    assert pub.uids("issue") == ["jira:example:issue:ABC-2"]
    assert pub.uids("comment") == ["jira:example:comment:ABC-2:100"]
    assert counts["baseline"] == 2  # the project and ABC-1
    assert state.saves == 1
    assert set(state.rows) == {"jira:example:project:ABC", "jira:example:issue:ABC-1",
                               "jira:example:issue:ABC-2", "jira:example:comment:ABC-2:100"}


async def test_issues_and_comments_say_who_their_people_are(jira, s):
    # Name and email beside the record, never in it; a hidden email is absent.
    row = issue("ABC-1", stamp(1), [comment("10")])
    row["fields"]["assignee"] = {"accountId": "acc-2", "displayName": "Bea",
                                 "emailAddress": "bea@example.com"}
    row["fields"]["reporter"] = {"accountId": "acc-3", "displayName": "acc-3"}
    jira.issues = {"ABC-1": row}
    pub = Published()
    await ingest.run(s, MemoryState(), pub)
    by_kind = {e.kind: e for e in pub.envs}
    i, c = by_kind["issue"], by_kind["comment"]
    assert i.people == {s.uid("account", "acc-2"): {"name": "Bea", "email": "bea@example.com"}}
    assert "bea@example.com" not in str(i.record)
    assert c.people == {s.uid("account", "acc-1"): {"name": "A"}}


async def test_a_comment_names_whom_it_mentions(jira, s):
    # By the issue's account when it names them, else by the mention's own name.
    asked = comment("11")
    asked["body"] = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "mention", "attrs": {"id": "acc-2", "text": "@Bea B."}},
        {"type": "mention", "attrs": {"id": "acc-4", "text": "@Dan Dev"}},
        {"type": "mention", "attrs": {"id": "acc-5"}},
        {"type": "text", "text": " can you estimate?"}]}]}
    # A restricted comment names acc-5; its name must not reach the public one.
    hidden = comment("12")
    hidden["visibility"] = {"type": "role", "value": "Developers"}
    hidden["body"] = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "mention", "attrs": {"id": "acc-5", "text": "@Secret Name"}}]}]}
    row = issue("ABC-1", stamp(1), [asked, hidden])
    row["fields"]["assignee"] = {"accountId": "acc-2", "displayName": "Bea",
                                 "emailAddress": "bea@example.com"}
    jira.issues = {"ABC-1": row}
    pub = Published()
    await ingest.run(s, MemoryState(), pub)
    c, h = (next(e for e in pub.envs if e.uid.endswith(f":{cid}")) for cid in ("11", "12"))
    assert c.record["mentioned_uids"] == [
        s.uid("account", "acc-2"), s.uid("account", "acc-4"), s.uid("account", "acc-5")]
    assert c.text == "@Bea B. @Dan Dev can you estimate?"
    assert h.record["mentioned_uids"] == [] and h.text is None
    assert h.people == {s.uid("account", "acc-1"): {"name": "A"}}
    assert c.people == {
        s.uid("account", "acc-1"): {"name": "A"},
        s.uid("account", "acc-2"): {"name": "Bea", "email": "bea@example.com"},
        s.uid("account", "acc-4"): {"name": "Dan Dev"},
    }


async def test_a_quiet_second_run_publishes_nothing(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(10))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    pub = Published()
    counts = await ingest.run(s, state, publish=pub)
    assert pub.envs == []
    assert counts["unchanged"] == 2


async def test_a_change_is_published_once_and_remembered(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    jira.issues["ABC-1"] = issue("ABC-1", stamp(1))
    pub = Published()
    await ingest.run(s, state, publish=pub)
    assert pub.uids("issue") == ["jira:example:issue:ABC-1"]
    again = Published()
    await ingest.run(s, state, publish=again)
    assert again.envs == []


def reassigned(hid: str, minutes_ago: int, to: str | None, was: str | None = None) -> dict:
    return {"id": hid, "created": stamp(minutes_ago),
            "author": {"accountId": "acc-9", "displayName": "Carl"},
            "items": [{"field": "assignee", "fieldId": "assignee",
                       "from": was, "fromString": was and f"Name {was}",
                       "to": to, "toString": to and f"Name {to}"},
                      {"field": "Rank", "fieldId": "customfield_10019", "from": None, "to": None}]}


async def test_a_reassignment_since_the_last_publish_is_one_change(jira, s):
    # From the changelog the refetch already carries; older history is not news.
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    row = issue("ABC-1", stamp(1))
    row["fields"]["assignee"] = {"accountId": "acc-2", "displayName": "Bea",
                                 "emailAddress": "bea@example.com"}
    row["changelog"] = {"total": 2, "histories": [reassigned("1", 900, "acc-7"),
                                                  reassigned("2", 2, "acc-2", was="acc-7")]}
    jira.issues["ABC-1"] = row
    pub = Published()
    await ingest.run(s, state, publish=pub)
    assert pub.uids("change") == ["jira:example:change:ABC-1:2:assignee"]
    ch = next(e for e in pub.envs if e.kind == "change")
    assert ch.record["from_uid"] == s.uid("account", "acc-7")
    assert ch.record["to_uid"] == s.uid("account", "acc-2")
    assert ch.record["author_uid"] == s.uid("account", "acc-9")
    assert ch.issue_summary == "Summary ABC-1"
    # The new assignee as the issue names them, the previous one by the changelog's name.
    assert ch.people == {s.uid("account", "acc-2"): {"name": "Bea", "email": "bea@example.com"},
                         s.uid("account", "acc-7"): {"name": "Name acc-7"},
                         s.uid("account", "acc-9"): {"name": "Carl"}}
    # History, not state: never remembered, never published again.
    assert ch.uid not in state.rows
    again = Published()
    await ingest.run(s, state, publish=again)
    assert again.envs == []


def moved(hid: str, minutes_ago: int, to: str, was: str) -> dict:
    return {"id": hid, "created": stamp(minutes_ago),
            "author": {"accountId": "acc-9", "displayName": "Carl"},
            "items": [{"field": "status", "fieldtype": "jira", "fieldId": "status",
                       "from": "10001", "fromString": was, "to": "10002", "toString": to}]}


async def test_a_status_change_since_the_last_publish_is_one_change(jira, s):
    # The move itself, which the issue's own record (its status now) can't say.
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    row = issue("ABC-1", stamp(1))
    row["changelog"] = {"total": 3, "histories": [
        moved("1", 900, "In Review", "In Progress"),
        reassigned("2", 3, "acc-2"),
        moved("3", 2, "Ready For Stage", "In Review"),
    ]}
    jira.issues["ABC-1"] = row
    pub = Published()
    await ingest.run(s, state, publish=pub)
    # Assigned, then moved, in the order they happened; the one before the last publish is not news.
    assert pub.uids("change") == ["jira:example:change:ABC-1:2:assignee",
                                  "jira:example:change:ABC-1:3:status"]
    ch = next(e for e in pub.envs if e.uid.endswith(":status"))
    assert ch.record["field"] == "status"
    assert (ch.record["from_value"], ch.record["to_value"]) == ("In Review", "Ready For Stage")
    # A status's ends are statuses, never accounts.
    assert ch.record["from_uid"] is None and ch.record["to_uid"] is None
    assert ch.record["author_uid"] == s.uid("account", "acc-9")
    assert ch.people == {s.uid("account", "acc-9"): {"name": "Carl"}}
    assert ch.issue_summary == "Summary ABC-1"
    reassignment = next(e for e in pub.envs if e.uid.endswith(":assignee"))
    assert reassignment.record["from_value"] is None and reassignment.record["to_value"] is None
    assert ch.uid not in state.rows


async def test_a_full_pass_reads_no_changelog_for_an_issue_that_did_not_move(jira, s, monkeypatch):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    jira.issues["ABC-1"]["changelog"] = {"total": 150, "histories": []}

    async def refused(*_a):
        raise AssertionError("read a changelog for an issue that did not move")

    monkeypatch.setattr(FakeJira, "changelog", refused)
    pub = Published()
    await ingest.run(s.model_copy(update={"full": True}), state, publish=pub)
    assert pub.uids("issue") and not pub.uids("change")


async def test_an_issue_seen_for_the_first_time_has_no_changes(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(1))}
    jira.issues["ABC-1"]["changelog"] = {"total": 1, "histories": [reassigned("1", 2, "acc-2")]}
    pub = Published()
    await ingest.run(s, MemoryState(), publish=pub)
    assert pub.uids("issue") and not pub.uids("change")


async def test_a_long_changelog_is_read_from_its_latest_page(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    row = issue("ABC-1", stamp(1))
    row["changelog"] = {"total": 150, "histories": [reassigned("1", 900, "acc-7")]}
    row["all_histories"] = [reassigned(str(n), 900, "acc-7") for n in range(1, 150)]
    row["all_histories"].append(reassigned("150", 2, None, was="acc-7"))
    jira.issues["ABC-1"] = row
    pub = Published()
    await ingest.run(s, state, publish=pub)
    assert pub.uids("change") == ["jira:example:change:ABC-1:150:assignee"]
    assert next(e for e in pub.envs if e.kind == "change").record["to_uid"] is None


async def test_a_deleted_issue_is_tombstoned_once(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600)), "ABC-2": issue("ABC-2", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    del jira.issues["ABC-2"]
    pub = Published()
    await ingest.run(s, state, publish=pub)
    gone = [e for e in pub.envs if e.deleted]
    assert [e.uid for e in gone] == ["jira:example:issue:ABC-2"]
    assert state.rows["jira:example:issue:ABC-2"]["deleted"] is True
    again = Published()
    await ingest.run(s, state, publish=again)
    assert again.envs == []


async def test_a_deleted_comment_is_found_when_its_issue_moves(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(10), [comment("1"), comment("2")])}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    jira.issues["ABC-1"] = issue("ABC-1", stamp(1), [comment("1")])
    pub = Published()
    await ingest.run(s, state, publish=pub)
    assert [e.uid for e in pub.envs if e.deleted] == ["jira:example:comment:ABC-1:2"]


async def test_a_failed_publish_remembers_nothing(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    jira.issues["ABC-1"] = issue("ABC-1", stamp(1))
    before = state.load()

    async def broken(_env):
        raise RuntimeError("topic unavailable")

    with pytest.raises(RuntimeError):
        await ingest.run(s, state, publish=broken)
    assert state.load() == before
    pub = Published()
    await ingest.run(s, state, publish=pub)
    assert pub.uids("issue") == ["jira:example:issue:ABC-1"]


async def test_a_dry_run_neither_publishes_nor_remembers(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(1))}
    state = MemoryState()
    counts = await ingest.run(s, state, publish=None)
    assert counts["issue"] == 1
    assert state.rows is None and state.saves == 0


def test_the_state_codec_round_trips_and_refuses_an_unknown_schema():
    rows = {"jira:example:issue:ABC-1": {"label": "Issue", "version": "x", "deleted": False}}
    assert decode(encode(rows)) == rows
    import gzip
    import json
    with pytest.raises(ValueError):
        decode(gzip.compress(json.dumps({"schema_version": 99, "rows": {}}).encode()))


def test_nothing_in_the_package_reaches_the_graph():
    import pathlib

    src = pathlib.Path(ingest.__file__).parent
    text = "\n".join(p.read_text() for p in src.glob("*.py"))
    for needle in ("MCP_URL", "Mycelium(", ".merge_nodes(", "osnova.example.com/mcp"):
        assert needle not in text, needle


async def test_a_comment_and_a_change_carry_their_issues_labels(jira, s):
    # Whose ticket it is (`osnova-<instance>`) without the issue's own envelope.
    jira.issues = {"ABC-1": issue("ABC-1", stamp(600))}
    state = MemoryState()
    await ingest.run(s, state, publish=Published())
    row = issue("ABC-1", stamp(1), [comment("10")])
    row["fields"]["labels"] = ["osnova-acme", "bug"]
    row["changelog"] = {"total": 1, "histories": [moved("1", 2, "Done", "In Progress")]}
    jira.issues["ABC-1"] = row
    pub = Published()
    await ingest.run(s, state, publish=pub)
    by_kind = {e.kind: e for e in pub.envs}
    assert by_kind["issue"].record["labels"] == ["osnova-acme", "bug"]
    assert by_kind["comment"].issue_labels == ["osnova-acme", "bug"]
    assert by_kind["change"].issue_labels == ["osnova-acme", "bug"]
    # Beside the record, never in it; and only where an issue is the record's own.
    assert "issue_labels" not in by_kind["comment"].record
    assert by_kind["issue"].issue_labels is None


async def test_an_issue_without_labels_gives_its_comments_none(jira, s):
    jira.issues = {"ABC-1": issue("ABC-1", stamp(1), [comment("10")])}
    pub = Published()
    await ingest.run(s, MemoryState(), publish=pub)
    assert next(e for e in pub.envs if e.kind == "comment").issue_labels is None
