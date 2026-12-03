from __future__ import annotations

import base64
import gzip
import json

import httpx
import respx

from osnova_connector import email as email_map
from osnova_connector import jira as jira_map
from osnova_connector.app import handle
from osnova_connector.config import Settings

S = Settings(
    mind_url="https://mind.test",
    mind_token="t",
    instance="opsway",
    jira_site="example",
    org_domains="example.com",
    push_service_account="pusher@x.iam.gserviceaccount.com",
    push_audience="https://c.test/push/email",
)
OBSERVE = "https://mind.test/v1/observe"


def mail(**over) -> dict:
    return {
        "gmail_id": "18f1",
        "thread_id": "t1",
        "rfc822_message_id": "CA+abc@mail.gmail.com",
        "mailbox": "Anna@Example.com",
        "sender": {"email": "jan@client.pl", "name": "Jan Kowalski"},
        "to": [{"email": "anna@example.com", "name": "Anna"}],
        "cc": [{"email": "peter@example.com"}],
        "subject": "Re: UAT dates",
        "sent_at": "2099-10-28T10:00:00+00:00",
        "label_ids": ["INBOX"],
        "label_names": ["INBOX"],
        "thread_key": "CA+root@mail.gmail.com",
        "body_text": "Yes, I confirm the 14th.",
        "thread_context": [
            {
                "sender": {"email": "anna@example.com", "name": "Anna"},
                "sent_at": "2026-10-27T09:00:00Z",
                "body_text": "Can we do UAT on the 14th?",
            }
        ],
        **over,
    }


def push(record: dict, gz: bool = False) -> dict:
    raw = json.dumps(record).encode()
    if gz:
        raw = gzip.compress(raw)
    attrs = {"content_encoding": "gzip"} if gz else {}
    return {
        "message": {"data": base64.b64encode(raw).decode(), "attributes": attrs},
        "subscription": "s",
    }


class TestEmail:
    def test_one_id_in_every_mailbox(self):
        assert email_map.email_id(mail()) == "email:CA+abc@mail.gmail.com"
        assert email_map.email_id(mail(rfc822_message_id=None)) == "email:anna@example.com:18f1"

    def test_noise_and_private(self):
        assert email_map.noise(mail(sender={"email": "no-reply@x.com"})) == "automatic sender"
        assert (
            email_map.noise(mail(label_ids=["CATEGORY_PROMOTIONS"])) == "promotions, social or spam"
        )
        assert email_map.noise(mail(subject="Invitation: Weekly @ Mon")) == "calendar notice"
        assert email_map.noise(mail()) is None
        assert email_map.is_private(mail(label_names=["Private/Family"]))
        assert email_map.is_private(mail(label_names=["PRIVATE"]))
        assert not email_map.is_private(mail(label_names=["Clients/Private", "Privateer"]))

    def test_jira_notifications_are_noise_people_at_atlassian_are_not(self):
        # sync/jira sends the same change as a Jira event; any Atlassian site's Jira sender.
        for sender in ("jira@example.atlassian.net", "Jira@Other-Site.atlassian.net "):
            jira = mail(sender={"email": sender, "name": "Anna (Jira)"}, subject="[JIRA] (EX-1)")
            assert email_map.noise(jira) == "Jira notification"
        # A due-date reminder comes from the same sender and is skipped too.
        due = mail(sender={"email": "jira@example.atlassian.net"}, subject="EX-60 due")
        assert email_map.noise(due) == "Jira notification"
        # A person at Atlassian, a look-alike domain, Confluence: still email.
        for sender in (
            "anna@atlassian.com",
            "jira@example.atlassian.net.evil.com",
            "jira.admin@example.atlassian.net",
            "confluence@example.atlassian.net",
        ):
            assert email_map.noise(mail(sender={"email": sender})) is None

    def test_the_event(self):
        e = email_map.to_event(mail(), "opsway")
        assert e["id"] == "email:CA+abc@mail.gmail.com"
        assert e["source"] == "gmail" and e["title"] == "Re: UAT dates"
        assert (
            "Earlier in the thread:\nAnna (2026-10-27): Can we do UAT on the 14th?" in e["summary"]
        )
        assert {"uid": "gmail:opsway:thread:CA+root@mail.gmail.com", "label": "Re: UAT dates"} in e[
            "refs"
        ]
        assert [p["uid"] for p in e["people"]] == [
            "email:opsway:jan@client.pl",
            "email:opsway:anna@example.com",
            "email:opsway:peter@example.com",
        ]


ISSUE = {
    "kind": "issue",
    "uid": "jira:opsway:issue:XYZ-12",
    "observed_at": "2026-10-29T10:00:00Z",
    "record": {
        "key": "XYZ-12",
        "summary": "Data migration",
        "status": "In Progress",
        "status_category": "In Progress",
        "priority": "High",
        "due_date": "2026-11-05",
        "issue_type": "Task",
        "project_uid": "jira:opsway:project:XYZ",
        "project_key": "XYZ",
        "assignee_uid": "jira:opsway:account:5:a",
        "updated_at": "2026-10-29T09:59:00Z",
        "labels": ["x"],
    },
}


class TestJira:
    def test_an_issue_state_is_one_event_and_a_shuffle_is_the_same_event(self):
        e = jira_map.to_event(ISSUE, "opsway")
        assert e["id"].startswith("jira:opsway:issue:XYZ-12:")
        assert e["title"] == "XYZ-12 Data migration: In Progress, High priority, due 2026-11-05"
        # The issue is named by its key and current summary; the project, whose name the
        # envelope doesn't carry, goes without a label so it can't overwrite a real one.
        assert {"uid": "jira:opsway:issue:XYZ-12", "label": "XYZ-12 Data migration"} in e["refs"]
        assert {"uid": "jira:opsway:project:XYZ"} in e["refs"]
        shuffled = {
            **ISSUE,
            "record": {**ISSUE["record"], "labels": ["y"], "updated_at": "2026-10-29T11:00:00Z"},
        }
        assert jira_map.to_event(shuffled, "opsway")["id"] == e["id"]
        moved = {**ISSUE, "record": {**ISSUE["record"], "status": "Done"}}
        assert jira_map.to_event(moved, "opsway")["id"] != e["id"]

    def test_a_comment_with_text_and_one_without(self):
        c = {
            "kind": "comment",
            "uid": "jira:opsway:comment:XYZ-12:10501",
            "observed_at": "2026-10-29T10:00:00Z",
            "text": "This is blocking our go-live.",
            "record": {
                "issue_key": "XYZ-12",
                "issue_uid": "jira:opsway:issue:XYZ-12",
                "author_uid": "jira:opsway:account:5:j",
                "created_at": "2026-10-29T09:58:00Z",
                "updated_at": "2026-10-29T09:58:00Z",
            },
        }
        e = jira_map.to_event(c, "opsway")
        assert e["id"] == "jira:opsway:comment:XYZ-12:10501:2026-10-29T09:58:00Z"
        assert e["summary"] == "This is blocking our go-live." and e["type"] == "comment"
        assert e["title"] == "XYZ-12: comment"
        # The project, from the issue key's prefix on the comment's site: Jira and Odoo meet on it.
        assert "jira:opsway:project:XYZ" in [r["uid"] for r in e["refs"]]
        assert jira_map.to_event({**c, "text": None}, "opsway") is None
        assert jira_map.to_event({**c, "deleted": True}, "opsway") is None

    def test_a_comment_names_its_issue_by_the_label_never_in_its_text(self):
        c = {
            "kind": "comment",
            "uid": "jira:example:comment:ABC-63:20001",
            "observed_at": "2026-10-29T10:00:00Z",
            "text": "Merged the two passes.",
            # jira-sync's envelope: the issue's summary as of this run, beside the record.
            "issue_summary": "Merge the duplicate accounts",
            "people": {"jira:example:account:7:o": {"name": "Oksana Example"}},
            "record": {
                "issue_key": "ABC-63",
                "issue_uid": "jira:example:issue:ABC-63",
                "author_uid": "jira:example:account:7:o",
                "created_at": "2026-10-29T09:00:00Z",
                "updated_at": "2026-10-29T09:30:00Z",
            },
        }
        e = jira_map.to_event(c, "opsway")
        # The title and text stay the comment's: a summary copied in would freeze on a rename.
        assert e["title"] == "ABC-63: comment edited by Oksana Example"
        assert "Merge the duplicate accounts" not in e["title"] + e["summary"]
        # The issue's current summary is its ref's label: Mind keeps the latest one per record.
        assert {
            "uid": "jira:example:issue:ABC-63",
            "label": "ABC-63 Merge the duplicate accounts",
        } in e["refs"]
        assert {"uid": "jira:example:project:ABC"} in e["refs"]
        # Without a summary, the issue ref goes unlabelled: a bare key mustn't overwrite its name.
        bare = jira_map.to_event({k: v for k, v in c.items() if k != "issue_summary"}, "opsway")
        assert {"uid": "jira:example:issue:ABC-63"} in bare["refs"]
        assert bare["title"] == "ABC-63: comment edited by Oksana Example"
        # A record that names its project keeps it.
        named = {**c, "record": {**c["record"], "project_uid": "jira:example:project:ORCX"}}
        refs = jira_map.to_event(named, "opsway")["refs"]
        assert "jira:example:project:ORCX" in [r["uid"] for r in refs]

    def test_people_are_their_address_and_name_and_never_change_the_event(self):
        known = {
            **ISSUE,
            "people": {
                "jira:opsway:account:5:a": {"name": "Anna Nowak", "email": "Anna@Example.com"},
                "jira:opsway:account:5:r": {"name": "Rob Reporter"},
            },
            "record": {**ISSUE["record"], "reporter_uid": "jira:opsway:account:5:r"},
        }
        e = jira_map.to_event(known, "opsway")
        # By address when Jira gave one, the uid mail, calendar, Grain and GitHub use.
        assert {
            "name": "Anna Nowak",
            "email": "anna@example.com",
            "part": "assignee",
            "uid": "email:opsway:anna@example.com",
        } in e["people"]
        # A hidden email: still named, still the account.
        assert {
            "name": "Rob Reporter",
            "part": "reporter",
            "uid": "jira:opsway:account:5:r",
        } in e["people"]
        assert "Assignee: Anna Nowak" in e["summary"]
        # Who they are isn't the issue's state: a rename re-sends the same event.
        renamed = {**known, "people": {"jira:opsway:account:5:a": {"name": "Anna Kowalska"}}}
        assert jira_map.to_event(renamed, "opsway")["id"] == e["id"]
        # Nobody known: the account alone, as before.
        bare = jira_map.to_event({**ISSUE}, "opsway")
        assert bare["people"] == [{"part": "assignee", "uid": "jira:opsway:account:5:a"}]
        assert "Assignee: unnamed" in bare["summary"]
        unassigned = {**ISSUE, "record": {**ISSUE["record"], "assignee_uid": None}}
        e2 = jira_map.to_event(unassigned, "opsway")
        assert "Unassigned" in e2["summary"] and e2["id"] != bare["id"]

    def test_a_comment_names_whom_it_mentions(self):
        # The ask has an addressee, in its people and its title.
        c = {
            "kind": "comment",
            "uid": "jira:example:comment:QRS-311:117576",
            "observed_at": "2026-11-11T12:00:00Z",
            "text": "@Sam Cho Can you take a look and estimate?",
            "people": {
                "jira:example:account:712020:z": {"name": "Zoe", "email": "zmora@example.com"},
                "jira:example:account:a1b2c3": {
                    "name": "Sam Cho",
                    "email": "S@example.com",
                },
                "jira:example:account:77ab": {"name": "Dan Dev"},
            },
            # jira:example:account:99zz is mentioned with no name: in its people, not its title.
            "record": {
                "issue_key": "QRS-311",
                "issue_uid": "jira:example:issue:QRS-311",
                "author_uid": "jira:example:account:712020:z",
                "mentioned_uids": [
                    "jira:example:account:a1b2c3",
                    "jira:example:account:712020:z",
                    "jira:example:account:77ab",
                    "jira:example:account:a1b2c3",
                    "jira:example:account:99zz",
                ],
                "created_at": "2026-11-11T11:45:01Z",
            },
        }
        e = jira_map.to_event(c, "opsway")
        assert e["title"] == "QRS-311: comment by Zoe, mentioning Sam Cho, Dan Dev"
        assert [(p["part"], p["uid"]) for p in e["people"]] == [
            ("by", "email:opsway:zmora@example.com"),
            ("mentioned", "email:opsway:s@example.com"),
            ("mentioned", "jira:example:account:77ab"),
            ("mentioned", "jira:example:account:99zz"),
        ]
        plain = {**c, "record": {**c["record"], "mentioned_uids": []}}
        assert jira_map.to_event(plain, "opsway")["title"] == "QRS-311: comment by Zoe"

    def test_a_comment_author_is_their_address(self):
        c = {
            "kind": "comment",
            "uid": "jira:opsway:comment:XYZ-12:7",
            "observed_at": "2026-10-29T10:00:00Z",
            "text": "Done.",
            "people": {"jira:opsway:account:5:j": {"name": "Jan", "email": "jan@client.pl"}},
            "record": {
                "issue_key": "XYZ-12",
                "issue_uid": "jira:opsway:issue:XYZ-12",
                "author_uid": "jira:opsway:account:5:j",
                "created_at": "2026-10-29T09:00:00Z",
            },
        }
        e = jira_map.to_event(c, "opsway")
        assert e["title"] == "XYZ-12: comment by Jan"
        assert e["people"] == [
            {
                "name": "Jan",
                "email": "jan@client.pl",
                "part": "by",
                "uid": "email:opsway:jan@client.pl",
            }
        ]

    def test_a_reassignment_is_its_own_event(self):
        change = {
            "kind": "change",
            "uid": "jira:opsway:change:XYZ-12:4711:assignee",
            "observed_at": "2026-10-29T10:00:00Z",
            "issue_summary": "Data migration",
            "people": {
                "jira:opsway:account:5:a": {"name": "Anna Nowak", "email": "anna@example.com"},
                "jira:opsway:account:5:b": {"name": "Bob"},
                "jira:opsway:account:5:c": {"name": "Carl", "email": "carl@example.com"},
            },
            "record": {
                "issue_key": "XYZ-12",
                "issue_uid": "jira:opsway:issue:XYZ-12",
                "field": "assignee",
                "from_uid": "jira:opsway:account:5:b",
                "to_uid": "jira:opsway:account:5:a",
                "author_uid": "jira:opsway:account:5:c",
                "created_at": "2026-10-29T09:58:00Z",
            },
        }
        e = jira_map.to_event(change, "opsway")
        # Keyed by its changelog entry: a re-publish is the same event, A to B and back is two.
        assert e["id"] == "jira:opsway:change:XYZ-12:4711:assignee"
        assert e["type"] == "issue.assigned"
        assert e["t"] == "2026-10-29T09:58:00Z"
        assert e["title"] == "XYZ-12: assigned to Anna Nowak (was Bob)"
        assert e["summary"] == "XYZ-12 assigned to Anna Nowak (was Bob), by Carl"
        assert {"uid": "jira:opsway:issue:XYZ-12", "label": "XYZ-12 Data migration"} in e["refs"]
        assert {"uid": "jira:opsway:project:XYZ"} in e["refs"]
        assert [(p["part"], p["uid"]) for p in e["people"]] == [
            ("assignee", "email:opsway:anna@example.com"),
            ("previous", "jira:opsway:account:5:b"),
            ("by", "email:opsway:carl@example.com"),
        ]
        dropped = {**change, "record": {**change["record"], "to_uid": None}}
        u = jira_map.to_event(dropped, "opsway")
        assert u["type"] == "issue.unassigned"
        assert u["title"] == "XYZ-12: unassigned (was Bob)"
        other = {**change, "record": {**change["record"], "field": "priority"}}
        assert jira_map.to_event(other, "opsway") is None

    def test_a_status_change_is_its_own_event(self):
        # The move itself, which the issue's own event can't tell from a later
        # edit to an issue already in that status.
        change = {
            "kind": "change",
            "uid": "jira:opsway:change:TUV-605:9001:status",
            "observed_at": "2026-11-10T10:00:00Z",
            "issue_summary": "Invoice export",
            "people": {"jira:opsway:account:5:c": {"name": "Carl", "email": "carl@example.com"}},
            "record": {
                "issue_key": "TUV-605",
                "issue_uid": "jira:opsway:issue:TUV-605",
                "field": "status",
                "from_uid": None,
                "to_uid": None,
                "from_value": "In Review",
                "to_value": "Ready For Stage",
                "author_uid": "jira:opsway:account:5:c",
                "created_at": "2026-11-10T09:58:00Z",
            },
        }
        e = jira_map.to_event(change, "opsway")
        assert e["id"] == "jira:opsway:change:TUV-605:9001:status"
        assert e["type"] == "issue.moved"
        assert e["t"] == "2026-11-10T09:58:00Z"
        assert e["title"] == "TUV-605: moved to Ready For Stage (was In Review)"
        assert e["summary"] == "TUV-605 moved to Ready For Stage (was In Review), by Carl"
        assert {"uid": "jira:opsway:issue:TUV-605", "label": "TUV-605 Invoice export"} in e["refs"]
        # The project's ref is what wakes its Tech Lead, who holds the Jira project as a record.
        assert {"uid": "jira:opsway:project:TUV"} in e["refs"]
        assert [(p["part"], p["uid"]) for p in e["people"]] == [
            ("by", "email:opsway:carl@example.com")
        ]
        first = {**change, "record": {**change["record"], "from_value": None}}
        assert jira_map.to_event(first, "opsway")["title"] == "TUV-605: moved to Ready For Stage"
        nowhere = {**change, "record": {**change["record"], "to_value": None}}
        assert jira_map.to_event(nowhere, "opsway") is None

    def test_a_project_name_in_the_envelope_labels_the_project(self):
        e = jira_map.to_event({**ISSUE, "project_name": "Granite"}, "opsway")
        assert {"uid": "jira:opsway:project:XYZ", "label": "Granite"} in e["refs"]

    def test_projects_and_accounts_make_no_event(self):
        assert (
            jira_map.to_event(
                {"kind": "project", "uid": "jira:opsway:project:XYZ", "record": {}}, "opsway"
            )
            is None
        )
        assert (
            jira_map.to_event(
                {"kind": "account", "uid": "jira:opsway:account:5:a", "record": {}}, "opsway"
            )
            is None
        )


class TestPush:
    @respx.mock
    async def test_an_email_reaches_mind_once_noise_and_private_never(self):
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(202, json={"accepted": ["email:CA+abc@mail.gmail.com"]})
        )
        assert await handle("email", push(mail(), gz=True), S) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)
        assert sent["events"][0]["id"] == "email:CA+abc@mail.gmail.com" and "backfill" not in sent
        assert route.calls[0].request.headers["authorization"] == "Bearer t"
        assert await handle("email", push(mail(sender={"email": "noreply@x.com"})), S) == (
            204,
            "noise",
        )
        jira = mail(sender={"email": "jira@example.atlassian.net"}, rfc822_message_id="JIRA.1@x")
        assert await handle("email", push(jira), S) == (204, "noise")
        assert await handle("email", push(mail(label_names=["Private"])), S) == (204, "private")
        assert route.call_count == 1

    @respx.mock
    async def test_history_is_sent_as_history(self):
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(200, json=[{"merged": False, "kept": False}])
        )
        assert await handle("email", push(mail(sent_at="2020-01-01T00:00:00+00:00")), S) == (
            204,
            "ingested",
        )
        assert json.loads(route.calls[0].request.content)["backfill"] is True

    @respx.mock
    async def test_mind_down_is_a_retry(self):
        respx.post(OBSERVE).mock(return_value=httpx.Response(503))
        status, _ = await handle("jira", push(ISSUE), S)
        assert status == 503

    @respx.mock
    async def test_a_token_with_a_trailing_newline_is_sent_bare(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        newline = Settings(**{**S.model_dump(), "mind_token": "t\n"})
        assert newline.mind_token == "t"
        await handle("jira", push(ISSUE), newline)
        assert route.calls[0].request.headers["authorization"] == "Bearer t"

    @respx.mock
    async def test_a_request_that_cant_be_built_says_why(self):
        respx.post(OBSERVE).mock(side_effect=httpx.LocalProtocolError("Illegal header value"))
        status, outcome = await handle("jira", push(ISSUE), S)
        assert status == 503
        assert "malformed" in outcome and "Mind token" in outcome

    async def test_no_token_is_a_retry_and_garbage_is_acknowledged(self):
        no_token = Settings(**{**S.model_dump(), "mind_token": ""})
        assert (await handle("jira", push(ISSUE), no_token))[0] == 503
        assert await handle(
            "email", {"message": {"data": base64.b64encode(b"not json").decode()}}, S
        ) == (204, "not a record")
