from __future__ import annotations

import os

# Before any github_reader import: Settings has required fields.
os.environ.setdefault("PROJECT_ID", "test-proj")
os.environ.setdefault("TOPIC_PROJECT_ID", "test-topics")
os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")

import hashlib  # noqa: E402
import hmac  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from github_reader import app as app_module  # noqa: E402
from github_reader.config import Settings  # noqa: E402
from github_reader.people import Directory  # noqa: E402
from github_reader.pulls import Holds  # noqa: E402

SECRET = "test-webhook-secret"  # noqa: S105


def sign(body: bytes, secret: str = SECRET) -> dict:
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body,
                                                        hashlib.sha256).hexdigest()}


class FakePublisher:
    def __init__(self) -> None:
        self.published: list[tuple[bytes, dict]] = []
        self.fail: Exception | None = None

    async def publish(self, data: bytes, **attributes: str) -> None:
        if self.fail:
            raise self.fail
        self.published.append((data, attributes))


class FakeGitHub:
    def __init__(self, runs: list[dict] | None = None, fail: bool = False,
                 attempt: str | None = None, pulls: list[dict] | None = None,
                 commits: list[dict] | None = None) -> None:
        self.runs = runs or []
        self.fail = fail
        self.attempt = attempt
        self.pulls = pulls or []
        self.commits = commits or []
        self.calls: list[tuple] = []
        self.attempts: list[tuple] = []
        self.pull_calls: list[tuple] = []
        self.commit_calls: list[tuple] = []

    async def branch_pulls(self, repo, owner, branch):
        self.pull_calls.append((repo, owner, branch))
        if self.fail:
            raise RuntimeError("api down")
        return self.pulls

    async def pull_commits(self, repo, number):
        self.commit_calls.append((repo, number))
        if self.fail:
            raise RuntimeError("api down")
        return self.commits

    async def completed_runs(self, repo, workflow_id, branch):
        self.calls.append((repo, workflow_id, branch))
        if self.fail:
            raise RuntimeError("api down")
        return self.runs

    async def attempt_conclusion(self, repo, run_id, attempt):
        self.attempts.append((repo, run_id, attempt))
        return self.attempt


@asynccontextmanager
async def _noop_lifespan(app):
    yield


@pytest.fixture
def client():
    s = Settings(project_id="p", topic_project_id="t", webhook_secret=SECRET,
                 expected_account="opsway", org_domains="example.com",
                 login_emails="ext-dev=ext.dev@example.com")
    app_module.deps.settings = s
    app_module.deps.webhook_secret = SECRET
    app_module.deps.publisher = FakePublisher()
    app_module.deps.directory = Directory(s.domains, s.fixed_emails)
    app_module.deps.directory.load([
        {"login": "Anna", "name": "Anna K",
         "organizationVerifiedDomainEmails": ["anna@example.com"]},
    ])
    app_module.deps.github = None
    app_module.deps.holds = Holds(s.push_hold_seconds, s.held_max)
    # Bypass lifespan: it would reach Secret Manager and GitHub.
    app_module.app.router.lifespan_context = _noop_lifespan
    return TestClient(app_module.app)
