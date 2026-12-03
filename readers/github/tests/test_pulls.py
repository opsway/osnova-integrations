"""A push in the light of its branch's pull requests, and the hold on a new branch (OSNOVA-90)."""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from github_reader import app as app_module
from github_reader import pulls
from github_reader.pulls import Holds

from .conftest import FakeGitHub
from .test_events import deliver, published

PR = {"number": 7, "state": "open", "draft": False, "title": "Read the webhook",
      "html_url": "https://github.com/opsway/repo/pull/7", "created_at": "2026-12-02T10:00:03Z",
      "merged_at": None, "user": {"login": "anna", "type": "User", "id": 1}, "body": "long"}


def a_push(branch="feat/x", created=False, **over) -> dict:
    return {
        "ref": f"refs/heads/{branch}", "created": created, "deleted": False,
        "repository": {"full_name": "opsway/repo", "default_branch": "main",
                       "owner": {"login": "opsway", "type": "Organization"}},
        "sender": {"login": "anna", "type": "User"},
        "commits": [{"id": "abc", "message": "OSNOVA-90 hold",
                     "author": {"name": "Anna", "email": "anna@example.com",
                                "username": "anna"}}],
        **over,
    }


def record(data: bytes) -> dict:
    return json.loads(data)


# -- which pushes ----------------------------------------------------------------------------


def test_feature_branch_excludes_default_and_excepted_any_case():
    excepted = frozenset({"main", "stage", "live"})
    assert pulls.feature_branch(a_push(), excepted) == "feat/x"
    assert pulls.feature_branch(a_push("Live"), excepted) is None
    assert pulls.feature_branch(a_push("stage"), excepted) is None
    develop = a_push("develop")
    develop["repository"]["default_branch"] = "develop"
    assert pulls.feature_branch(develop, excepted) is None
    assert pulls.feature_branch({**a_push(), "deleted": True}, excepted) is None
    assert pulls.feature_branch({**a_push(), "ref": "refs/tags/v1"}, excepted) is None


# -- pushes that are published at once ------------------------------------------------------


def test_main_push_is_neither_held_nor_looked_up(client):
    app_module.deps.github = FakeGitHub(pulls=[PR])
    assert deliver(client, a_push("main", created=True)).status_code == 204
    rec = record(published(client)[0][0])
    assert "pulls" not in rec and "held_seconds" not in rec
    assert app_module.deps.github.pull_calls == []
    assert len(app_module.deps.holds) == 0


def test_push_to_an_existing_branch_carries_its_pulls(client):
    app_module.deps.github = FakeGitHub(pulls=[PR])
    assert deliver(client, a_push()).status_code == 204
    rec = record(published(client)[0][0])
    assert rec["pulls"] == [{"number": 7, "state": "open", "draft": False,
                             "title": "Read the webhook",
                             "html_url": "https://github.com/opsway/repo/pull/7",
                             "created_at": "2026-12-02T10:00:03Z", "merged_at": None,
                             "user": {"login": "anna", "type": "User"}}]
    assert "held_seconds" not in rec
    assert app_module.deps.github.pull_calls == [("opsway/repo", "opsway", "feat/x")]


def test_failed_lookup_still_publishes_without_pulls(client):
    app_module.deps.github = FakeGitHub(fail=True)
    assert deliver(client, a_push()).status_code == 204
    assert record(published(client)[0][0])["pulls"] is None


def test_without_the_app_a_new_branch_is_not_held(client):
    assert deliver(client, a_push(created=True)).status_code == 204
    assert record(published(client)[0][0])["pulls"] is None


def test_pull_request_opened_carries_its_commits(client):
    app_module.deps.github = FakeGitHub(commits=[{
        "sha": "abc", "html_url": "https://github.com/opsway/repo/commit/abc",
        "commit": {"message": "OSNOVA-90 hold", "author": {"name": "Ext", "email": "e@x.com"}},
        "author": {"login": "ext-dev", "type": "User"}}])
    payload = {"action": "opened", "pull_request": {**PR},
               "repository": a_push()["repository"], "sender": {"login": "anna", "type": "User"}}
    assert deliver(client, payload, event="pull_request").status_code == 204
    rec = record(published(client)[0][0])
    assert rec["commits"] == [{"id": "abc", "message": "OSNOVA-90 hold",
                               "url": "https://github.com/opsway/repo/commit/abc",
                               "author": {"name": "Ext", "email": "e@x.com",
                                          "username": "ext-dev"}}]
    # A commit's author is a person the record names, like a push's.
    assert rec["people"]["ext-dev"] == {"email": "ext.dev@example.com"}
    assert app_module.deps.github.commit_calls == [("opsway/repo", 7)]


def test_other_pull_request_actions_are_not_looked_up(client):
    app_module.deps.github = FakeGitHub(commits=[{"sha": "abc"}])
    payload = {"action": "closed", "pull_request": {**PR},
               "repository": a_push()["repository"], "sender": {"login": "anna", "type": "User"}}
    assert deliver(client, payload, event="pull_request").status_code == 204
    assert "commits" not in record(published(client)[0][0])
    assert app_module.deps.github.commit_calls == []


# -- the hold -------------------------------------------------------------------------------


def test_new_branch_is_held_then_published_with_the_pull_request_opened_meanwhile(client):
    gh = FakeGitHub()
    app_module.deps.github = gh
    with TestClient(app_module.app) as c:
        assert deliver(c, a_push(created=True)).status_code == 202
        assert published(c) == [] and len(app_module.deps.holds) == 1
        gh.pulls = [PR]  # opened while the push waited
        c.portal.call(app_module.deps.holds.flush, 5)
    [(data, attrs)] = published(client)
    rec = record(data)
    assert rec["held_seconds"] == 120 and rec["pulls"][0]["number"] == 7
    assert rec["event"] == "push" and rec["delivery"] == "d-1"
    assert attrs["event"] == "push"
    assert gh.pull_calls == [("opsway/repo", "opsway", "feat/x")]  # looked up once, at release


def test_new_branch_without_a_pull_request_is_published_after_the_hold(client):
    app_module.deps.github = FakeGitHub()
    app_module.deps.holds = Holds(0.2, 10)
    with TestClient(app_module.app) as c:
        assert deliver(c, a_push(created=True)).status_code == 202
        assert published(c) == []
        c.portal.call(asyncio.sleep, 0.5)
        [(data, _)] = published(c)
    rec = record(data)
    assert rec["pulls"] == [] and rec["held_seconds"] == 0.2


def test_held_push_whose_lookup_fails_goes_without_pulls(client):
    gh = FakeGitHub()
    app_module.deps.github = gh
    with TestClient(app_module.app) as c:
        assert deliver(c, a_push(created=True)).status_code == 202
        gh.fail = True
        c.portal.call(app_module.deps.holds.flush, 5)
    rec = record(published(client)[0][0])
    assert rec["pulls"] is None and rec["held_seconds"] == 120


def test_shutdown_publishes_what_is_held(client, monkeypatch):
    # The real lifespan, its start replaced by what the fixture set: only its `finally` runs.
    app_module.deps.github = FakeGitHub()
    monkeypatch.setattr(app_module, "get_settings", lambda: app_module.deps.settings)
    monkeypatch.setattr(app_module, "_configure_logging", lambda level: None)

    async def same(*args):
        return app_module.deps.webhook_secret

    monkeypatch.setattr(app_module.secrets, "resolve", same)
    publisher, github = app_module.deps.publisher, app_module.deps.github
    monkeypatch.setattr(app_module, "Publisher", lambda *a: publisher)
    app_module.deps.settings.app_id = ""  # no App: lifespan starts no refresh, sets github None
    app_module.app.router.lifespan_context = app_module.lifespan
    with TestClient(app_module.app) as c:
        app_module.deps.github = github
        assert deliver(c, a_push(created=True)).status_code == 202
        assert published(c) == []
    # Leaving the context is the SIGTERM: the held push went before the loop closed.
    assert record(published(client)[0][0])["held_seconds"] == 120


def test_hold_full_publishes_at_once(client):
    app_module.deps.github = FakeGitHub()
    app_module.deps.holds = Holds(120, 0)
    assert deliver(client, a_push(created=True)).status_code == 204
    rec = record(published(client)[0][0])
    assert rec["pulls"] == [] and "held_seconds" not in rec


def test_held_publish_is_tried_again(client):
    app_module.deps.github = FakeGitHub()
    publisher = app_module.deps.publisher
    calls = {"n": 0}
    real = publisher.publish

    async def flaky(data, **attributes):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pubsub blip")
        await real(data, **attributes)

    publisher.publish = flaky
    with TestClient(app_module.app) as c:
        assert deliver(c, a_push(created=True)).status_code == 202
        c.portal.call(app_module.deps.holds.flush, 5)
    assert calls["n"] == 2 and len(published(client)) == 1


async def test_holds_release_on_time_and_on_flush():
    released: list[str] = []

    def releaser(name):
        async def release():
            released.append(name)
        return release

    holds = Holds(0.05, 10)
    assert holds.hold(releaser("timed"))
    await asyncio.sleep(0.01)
    assert released == []  # still held
    await asyncio.sleep(0.2)
    assert released == ["timed"] and len(holds) == 0

    holds = Holds(3600, 10)
    assert holds.hold(releaser("flushed"))
    await asyncio.sleep(0.01)
    assert released == ["timed"]
    await holds.flush(1)
    assert released == ["timed", "flushed"]
    assert not Holds(0, 10).hold(releaser("never"))  # no hold configured
