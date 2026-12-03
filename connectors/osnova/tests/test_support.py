"""OSNOVA support tickets into the client's own Mind."""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from osnova_connector import app as app_module
from osnova_connector import jira as jira_map
from osnova_connector import support
from osnova_connector.app import handle_support
from osnova_connector.config import Settings

# The deployment's own values, as its settings give them.
OURS = {"instance": "opsway", "jira_site": "example", "org_domains": "example.com"}
S = Settings(
    **OURS,
    mind_url="https://mind.test",
    mind_token="opsway-token",
    push_service_account="pusher@x.iam.gserviceaccount.com",
    push_audience="https://c.test",
    support_instances="globex:osnova.globex.example:osnova-mind-token-globex",
)
GLBX = "https://osnova.globex.example/mind/v1/observe"
TOKENS = {"SUPPORT_MIND_TOKEN_GLOBEX": "mind_globex\n"}

PEOPLE = {
    "jira:example:account:5:anna": {"name": "Anna Nowak", "email": "anna@example.com"},
    "jira:example:account:5:ai": {"name": "AI Agent", "email": "bot@example.com"},
    "jira:example:account:5:x": {"email": "contractor@gmail.com"},
}

ISSUE = {
    "kind": "issue",
    "uid": "jira:example:issue:OSNOVA-12",
    "observed_at": "2099-12-02T10:00:00Z",
    "people": PEOPLE,
    "record": {
        "key": "OSNOVA-12",
        "summary": "Bob doesn't see a connector",
        "status": "In Progress",
        "issue_type": "Bug",
        "project_uid": "jira:example:project:OSNOVA",
        "project_key": "OSNOVA",
        "assignee_uid": "jira:example:account:5:anna",
        "reporter_uid": "jira:example:account:5:ai",
        "updated_at": "2099-12-02T09:59:00Z",
        "labels": ["osnova-globex"],
    },
}

COMMENT = {
    "kind": "comment",
    "uid": "jira:example:comment:OSNOVA-12:10456",
    "observed_at": "2099-12-02T10:00:00Z",
    "text": "Fixed on our side, please try again. Anna (anna@example.com)",
    "issue_summary": "Bob doesn't see a connector",
    "issue_labels": ["osnova-globex"],
    "people": PEOPLE,
    "record": {
        "issue_key": "OSNOVA-12",
        "issue_uid": "jira:example:issue:OSNOVA-12",
        "author_uid": "jira:example:account:5:anna",
        "mentioned_uids": ["jira:example:account:5:ai", "jira:example:account:5:x"],
        "created_at": "2099-12-02T09:58:00Z",
        "updated_at": "2099-12-02T09:58:00Z",
    },
}

MOVED = {
    "kind": "change",
    "uid": "jira:example:change:OSNOVA-12:9001:status",
    "observed_at": "2099-12-02T10:00:00Z",
    "issue_summary": "Bob doesn't see a connector",
    "issue_labels": ["osnova-globex"],
    "people": PEOPLE,
    "record": {
        "issue_key": "OSNOVA-12",
        "issue_uid": "jira:example:issue:OSNOVA-12",
        "field": "status",
        "from_value": "In Progress",
        "to_value": "Done",
        "author_uid": "jira:example:account:5:anna",
        "created_at": "2099-12-02T09:57:00Z",
    },
}


def push(record: dict) -> dict:
    return {"message": {"data": base64.b64encode(json.dumps(record).encode()).decode()}}


def event_id(envelope: dict) -> str:
    return jira_map.to_event(envelope, "opsway")["id"]


def with_labels(envelope: dict, labels: list[str] | None) -> dict:
    if envelope["kind"] == "issue":
        return {**envelope, "record": {**envelope["record"], "labels": labels or []}}
    return {**envelope, "issue_labels": labels}


class TestConfig:
    def test_clients_by_key(self):
        clients = support.parse(
            " globex:Osnova.Globex.example:osnova-mind-token-globex ,"
            "acme-pl:osnova.acme.pl:osnova-mind-token-acme-pl,",
            "opsway",
        )
        assert clients["globex"] == support.Client(
            "globex", "osnova.globex.example", "osnova-mind-token-globex"
        )
        assert clients["globex"].mind_url == "https://osnova.globex.example/mind"
        assert clients["acme-pl"].token_env == "SUPPORT_MIND_TOKEN_ACME_PL"
        assert support.parse("", "opsway") == {}
        assert list(support.parse("1a:x.pl:s", "opsway")) == ["1a"]

    @pytest.mark.parametrize(
        "raw",
        [
            # The deployment's own Mind hears every issue through /push/jira.
            "opsway:app.os-nova.ai:osnova-mind-token",
            "globex:osnova.globex.example",
            "Globex:osnova.globex.example:s",
            # support's own rule: 2 to 16 of a-z, 0-9 and -.
            "o:osnova.globex.example:s",
            "globex-holdings-x:osnova.globex.example:s",
            # The token goes to a host, never to a URL, a port or a path.
            "globex:https://osnova.globex.example:s",
            "globex:osnova.globex.example/mind:s",
            "globex:osnova.globex.example:bad secret",
            "globex:a.pl:s,globex:b.pl:s",
        ],
    )
    def test_a_wrong_list_stops_the_service(self, raw):
        with pytest.raises(ValidationError):
            Settings(**OURS, support_instances=raw)

    def test_a_token_is_read_bare_from_its_own_variable(self):
        c = S.support_clients["globex"]
        assert support.token(c, TOKENS) == "mind_globex"
        assert support.token(c, {}) == ""


class TestWhichTickets:
    @pytest.mark.parametrize("envelope", [ISSUE, COMMENT, MOVED])
    def test_a_clients_ticket_goes_to_the_client(self, envelope):
        assert support.targets(envelope, "example", "OSNOVA", S.support_clients) == ["globex"]

    @pytest.mark.parametrize("envelope", [ISSUE, COMMENT, MOVED])
    def test_others_go_nowhere(self, envelope):
        clients = S.support_clients

        def to(e: dict) -> list[str]:
            return support.targets(e, "example", "OSNOVA", clients)

        # OpsWay's own tickets: its Mind has them already.
        assert to(with_labels(envelope, ["osnova-opsway"])) == []
        # An instance not configured, or no label at all.
        assert to(with_labels(envelope, ["osnova-acme"])) == []
        assert to(with_labels(envelope, None)) == []
        # Another site, or another project, whatever its labels.
        assert support.targets(envelope, "opsway", "OSNOVA", clients) == []
        assert support.targets(envelope, "example", "XYZ", clients) == []

    def test_a_comment_from_a_sync_without_issue_labels_goes_nowhere(self):
        old = {k: v for k, v in COMMENT.items() if k != "issue_labels"}
        assert support.targets(old, "example", "OSNOVA", S.support_clients) == []

    def test_several_clients_each_once(self):
        two = Settings(
            **OURS,
            support_instances="globex:osnova.globex.example:a,acme:osnova.acme.pl:b"
        )
        labelled = with_labels(ISSUE, ["osnova-acme", "x", "osnova-globex", "osnova-acme"])
        assert support.targets(labelled, "example", "OSNOVA", two.support_clients) == [
            "acme",
            "globex",
        ]

    def test_accounts_and_projects_are_no_tickets(self):
        for kind in ("project", "account"):
            e = {"kind": kind, "uid": f"jira:example:{kind}:OSNOVA", "record": {}}
            assert support.targets(e, "example", "OSNOVA", S.support_clients) == []


class TestTheEvent:
    def event(self, envelope: dict) -> dict:
        return support.for_client(
            jira_map.to_event(support.without_addresses(envelope), "globex")
        )

    @pytest.mark.parametrize("envelope", [ISSUE, COMMENT, MOVED])
    def test_the_same_event_as_opsways_with_no_address(self, envelope):
        ours = jira_map.to_event(envelope, "opsway")
        theirs = self.event(envelope)
        # The same id, uids, title and kind: one ticket, one name, in every Mind. The title
        # differs only where OpsWay's would name someone by address.
        assert theirs["id"] == ours["id"] and theirs["type"] == ours["type"]
        assert theirs["refs"] == ours["refs"]
        named = {u: p for u, p in PEOPLE.items() if p.get("name")}
        named_event = jira_map.to_event({**envelope, "people": named}, "opsway")
        assert theirs["title"] == named_event["title"]
        # No staff address anywhere outside what someone wrote in a comment's text.
        said = envelope.get("text") or ""
        sent = json.dumps({k: v for k, v in theirs.items() if k != "summary"})
        sent += (theirs.get("summary") or "").replace(said, "")
        assert "@example.com" not in sent and "gmail.com" not in sent
        assert "email:" not in sent

    def test_people_by_name_only(self):
        e = self.event(COMMENT)
        assert e["people"] == [
            {"name": "Anna Nowak", "part": "by"},
            {"name": "AI Agent", "part": "mentioned"},
        ]
        assert e["title"] == "OSNOVA-12: comment by Anna Nowak, mentioning AI Agent"
        # Its text in full, as OpsWay's Mind gets it.
        assert e["summary"] == COMMENT["text"]
        assert {"uid": "jira:example:project:OSNOVA"} in e["refs"]
        assert {
            "uid": "jira:example:issue:OSNOVA-12",
            "label": "OSNOVA-12 Bob doesn't see a connector",
        } in e["refs"]

    def test_an_issue_names_its_assignee(self):
        e = self.event(ISSUE)
        assert e["title"] == "OSNOVA-12 Bob doesn't see a connector: In Progress"
        assert "Assignee: Anna Nowak" in e["summary"]
        assert e["people"] == [
            {"name": "Anna Nowak", "part": "assignee"},
            {"name": "AI Agent", "part": "reporter"},
        ]

    def test_a_move(self):
        e = self.event(MOVED)
        assert e["type"] == "issue.moved"
        assert e["summary"] == "OSNOVA-12 moved to Done (was In Progress), by Anna Nowak"

    def test_nobody_named_is_no_people(self):
        e = self.event({**MOVED, "people": {}})
        assert "people" not in e
        assert e["summary"] == "OSNOVA-12 moved to Done (was In Progress), by someone"


class TestPush:
    @respx.mock
    async def test_a_ticket_reaches_the_clients_mind_with_its_token(self):
        theirs = respx.post(GLBX).mock(
            return_value=httpx.Response(202, json={"accepted": [event_id(COMMENT)]})
        )
        ours = respx.post("https://mind.test/v1/observe")
        status, outcome = await handle_support(push(COMMENT), S, environ=TOKENS)
        assert (status, outcome) == (204, "globex ingested")
        assert theirs.calls[0].request.headers["authorization"] == "Bearer mind_globex"
        sent = json.loads(theirs.calls[0].request.content)
        assert sent["events"][0]["id"] == event_id(COMMENT) and "backfill" not in sent
        # OpsWay's Mind is never sent anything from here.
        assert not ours.called

    @respx.mock
    async def test_old_news_is_history(self):
        route = respx.post(GLBX).mock(return_value=httpx.Response(200, json=[{}]))
        old = {**MOVED, "record": {**MOVED["record"], "created_at": "2020-01-01T00:00:00Z"}}
        assert (await handle_support(push(old), S, environ=TOKENS))[0] == 204
        assert json.loads(route.calls[0].request.content)["backfill"] is True

    @respx.mock
    async def test_not_a_clients_ticket_sends_nothing(self):
        route = respx.post(GLBX)
        for e in (
            with_labels(ISSUE, ["osnova-opsway"]),
            {**COMMENT, "text": None},  # restricted: never
            {**COMMENT, "deleted": True, "record": {}},
        ):
            assert (await handle_support(push(e), S, environ=TOKENS))[0] == 204
        assert await handle_support({"message": {}}, S, environ=TOKENS) == (204, "not a record")
        assert not route.called

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(503),
            httpx.Response(401),
            # Never followed: the token goes to the client's own host only.
            httpx.Response(302, headers={"location": "https://elsewhere.test/v1/observe"}),
        ],
    )
    @respx.mock
    async def test_a_client_mind_that_didnt_take_it_is_a_retry(self, answer):
        respx.post(GLBX).mock(return_value=answer)
        elsewhere = respx.post("https://elsewhere.test/v1/observe")
        status, outcome = await handle_support(push(ISSUE), S, environ=TOKENS)
        assert status == 503 and outcome.startswith("globex's Mind didn't take it")
        assert "mind_globex" not in outcome
        assert not elsewhere.called

    async def test_no_token_is_a_retry(self):
        assert await handle_support(push(ISSUE), S, environ={}) == (
            503,
            "no Mind token for globex",
        )

    @respx.mock
    async def test_one_client_down_retries_the_push_and_the_other_keeps_one(self):
        two = Settings(
            **{
                **S.model_dump(),
                "support_instances": "globex:osnova.globex.example:a,acme:osnova.acme.pl:b",
            }
        )
        tokens = {**TOKENS, "SUPPORT_MIND_TOKEN_ACME": "mind_acme"}
        labelled = with_labels(ISSUE, ["osnova-globex", "osnova-acme"])
        ok = respx.post(GLBX).mock(return_value=httpx.Response(202, json={"accepted": []}))
        respx.post("https://osnova.acme.pl/mind/v1/observe").mock(return_value=httpx.Response(503))
        status, outcome = await handle_support(push(labelled), two, environ=tokens)
        # Every client is tried; the push is retried because one didn't take it.
        assert status == 503
        assert outcome == "globex refused, acme's Mind didn't take it: HTTPStatusError"
        assert ok.call_count == 1

    @respx.mock
    async def test_a_client_without_a_token_doesnt_stop_the_others(self):
        two = Settings(
            **OURS,
            support_instances="globex:osnova.globex.example:a,acme:osnova.acme.pl:b"
        )
        ok = respx.post(GLBX).mock(return_value=httpx.Response(202, json={"accepted": []}))
        labelled = with_labels(ISSUE, ["osnova-acme", "osnova-globex"])
        status, outcome = await handle_support(push(labelled), two, environ=TOKENS)
        assert status == 503 and outcome.startswith("no Mind token for acme")
        assert ok.call_count == 1

    @respx.mock
    async def test_a_slow_client_is_bounded(self):
        async def slow(_request):
            await asyncio.sleep(5)
            return httpx.Response(202, json={"accepted": []})

        respx.post(GLBX).mock(side_effect=slow)
        quick = Settings(**{**S.model_dump(), "support_timeout": 0.05})
        status, outcome = await handle_support(push(ISSUE), quick, environ=TOKENS)
        assert (status, outcome) == (503, "globex's Mind didn't take it: TimeoutError")

    @respx.mock
    async def test_a_label_removed_later_sends_nothing(self):
        route = respx.post(GLBX).mock(return_value=httpx.Response(202, json={"accepted": []}))
        assert (await handle_support(push(ISSUE), S, environ=TOKENS))[0] == 204
        # A later run: the label is gone from the issue, and from its comments' and changes'.
        later = {**ISSUE, "record": {**ISSUE["record"], "status": "Done", "labels": ["bug"]}}
        for e in (later, with_labels(COMMENT, ["bug"]), with_labels(MOVED, None)):
            assert await handle_support(push(e), S, environ=TOKENS) == (
                204,
                "not a client's ticket",
            )
        assert route.call_count == 1


class TestTheRoute:
    """/push/jira-support over HTTP: Pub/Sub's token checked, then the push handled."""

    @pytest.fixture
    def http(self, monkeypatch):
        monkeypatch.setattr(app_module, "get_settings", lambda: S)
        for k, v in TOKENS.items():
            monkeypatch.setenv(k, v)

        def verify(token, _request, audience):
            if token != "good" or audience != S.push_audience:
                raise ValueError("bad token")
            return {"email": S.push_service_account, "email_verified": True}

        monkeypatch.setattr(app_module.id_token, "verify_oauth2_token", verify)
        return TestClient(app_module.app)

    @respx.mock
    def test_only_pubsubs_push_is_handled(self, http):
        respx.route(host="testserver").pass_through()
        route = respx.post(GLBX).mock(return_value=httpx.Response(202, json={"accepted": []}))
        assert http.post("/push/jira-support", json=push(ISSUE)).status_code == 401
        bad = {"authorization": "Bearer forged"}
        assert http.post("/push/jira-support", json=push(ISSUE), headers=bad).status_code == 401
        assert not route.called
        good = {"authorization": "Bearer good"}
        assert http.post("/push/jira-support", json=push(ISSUE), headers=good).status_code == 204
        assert route.calls[0].request.headers["authorization"] == "Bearer mind_globex"
