"""The webhook: verification is the gate, the payload goes as GitHub sent it."""

from __future__ import annotations

import json

from github_reader import app as app_module
from github_reader.publisher import TooLarge

from .conftest import FakeGitHub, sign


def deliver(client, payload: dict | bytes, event="push", headers=None, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    hdrs = {"X-GitHub-Event": event, "X-GitHub-Delivery": "d-1",
            **(sign(body) if headers is None else headers)}
    return client.post("/github/events", content=body, headers=hdrs)


def push(owner="opsway") -> dict:
    return {
        "ref": "refs/heads/main",
        "repository": {"full_name": f"{owner}/repo",
                       "owner": {"login": owner, "type": "Organization"}},
        "sender": {"login": "anna", "type": "User"},
        "commits": [{"id": "abc",
                     "author": {"name": "Ext", "email": "e@x.com", "username": "ext-dev"}}],
    }


def published(client):
    return app_module.deps.publisher.published


def test_unsigned_refused(client):
    assert deliver(client, push(), headers={}).status_code == 401
    assert published(client) == []


def test_wrong_signature_refused(client):
    r = deliver(client, push(), headers={"X-Hub-Signature-256": "sha256=00"})
    assert r.status_code == 401
    assert published(client) == []


def test_other_account_refused(client):
    assert deliver(client, push(owner="someone-else")).status_code == 403
    other_installation = {**push(), "installation": {"account": {"login": "someone-else"}}}
    assert deliver(client, other_installation).status_code == 403
    assert published(client) == []


def test_account_case_does_not_matter(client):
    assert deliver(client, {**push(), "organization": {"login": "OpsWay"}}).status_code == 204


def test_ping_is_not_published(client):
    # With an account, as GitHub sends it, so only the ping rule can stop it.
    ping = {"zen": "hi", "hook_id": 1, "organization": {"login": "opsway"}}
    assert deliver(client, ping, event="ping").status_code == 204
    assert published(client) == []


def test_about_no_account_is_not_published(client):
    assert deliver(client, {"action": "revoked", "sender": {"login": "a", "type": "User"}},
                   event="github_app_authorization").status_code == 204
    assert published(client) == []


def test_payload_goes_byte_for_byte_with_people(client):
    raw = json.dumps(push(), indent=3).encode()  # odd spacing: must survive unchanged
    assert deliver(client, None, raw=raw).status_code == 204
    [(data, attrs)] = published(client)
    assert data.endswith(b', "payload": ' + raw + b"}")
    rec = json.loads(data)
    assert rec["event"] == "push" and rec["delivery"] == "d-1" and rec["host"] == "github.com"
    assert rec["people"] == {
        "anna": {"email": "anna@example.com", "name": "Anna K"},
        "ext-dev": {"email": "ext.dev@example.com"},
    }
    assert rec["ci"] is None
    assert attrs == {"event": "push", "action": "", "delivery": "d-1", "repo": "opsway/repo"}


def test_publish_failure_is_503(client):
    app_module.deps.publisher.fail = RuntimeError("pubsub down")
    assert deliver(client, push()).status_code == 503


def test_too_large_is_dropped_not_retried(client):
    app_module.deps.publisher.fail = TooLarge("11000000 bytes after gzip")
    assert deliver(client, push()).status_code == 204


def test_oversized_body_refused(client):
    app_module.deps.settings.max_body_bytes = 10
    try:
        assert deliver(client, push()).status_code == 413
    finally:
        app_module.deps.settings.max_body_bytes = 26_214_400


def run_payload(number=12, conclusion="failure") -> dict:
    return {
        "action": "completed",
        "workflow_run": {"id": 900 + number, "run_number": number, "workflow_id": 7,
                         "head_branch": "main", "conclusion": conclusion},
        "repository": {"full_name": "opsway/repo", "owner": {"login": "opsway"}},
    }


def test_rerun_reads_its_previous_attempt(client):
    app_module.deps.github = FakeGitHub(runs=[{"id": 911, "run_number": 11,
                                               "conclusion": "success"}], attempt="failure")
    payload = run_payload(conclusion="success")
    payload["workflow_run"]["run_attempt"] = 2
    assert deliver(client, payload, event="workflow_run").status_code == 204
    assert json.loads(published(client)[0][0])["ci"]["previous_conclusion"] == "failure"
    assert app_module.deps.github.attempts == [("opsway/repo", 912, 1)]


def test_completed_run_gets_ci_context(client):
    app_module.deps.github = FakeGitHub(runs=[
        {"id": 912, "run_number": 12, "conclusion": "failure"},
        {"id": 911, "run_number": 11, "conclusion": "failure"},
        {"id": 910, "run_number": 10, "conclusion": "success"},
    ])
    assert deliver(client, run_payload(), event="workflow_run").status_code == 204
    rec = json.loads(published(client)[0][0])
    assert rec["ci"] == {"previous_conclusion": "failure", "last_success_id": 910,
                         "window_exhausted": False}
    assert app_module.deps.github.calls == [("opsway/repo", 7, "main")]


def test_ci_lookup_failure_still_publishes(client):
    app_module.deps.github = FakeGitHub(fail=True)
    assert deliver(client, run_payload(), event="workflow_run").status_code == 204
    assert json.loads(published(client)[0][0])["ci"] is None
