"""The Calendar REST client, the calendar publish envelope, and the rename."""

from __future__ import annotations

import gzip
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from google_reader import calendar_events as ce
from google_reader.config import CALENDAR_SCOPE, Settings
from google_reader.gcalendar import (
    CALENDAR_API,
    CalendarClient,
    CalendarUnavailable,
    SyncTokenExpired,
)

ROOT = Path(__file__).resolve().parents[1]
EVENTS = f"{CALENDAR_API}/calendars/primary/events"


class FakeImpersonator:
    def __init__(self) -> None:
        self.asked: list[tuple[str, list[str]]] = []

    async def token_for(self, subject, scopes):
        self.asked.append((subject, list(scopes)))
        return "tok"

    def forget(self, subject, scopes):
        pass


@pytest.fixture
def client(settings: Settings):
    imp = FakeImpersonator()
    http = httpx.AsyncClient()
    return CalendarClient(imp, http, settings), imp


@respx.mock
async def test_full_sync_starts_from_now_and_keeps_the_series_whole(client):
    cal, imp = client
    route = respx.get(EVENTS).mock(
        side_effect=[
            httpx.Response(200, json={"items": [{"id": "1"}], "nextPageToken": "p2"}),
            httpx.Response(200, json={"items": [{"id": "2"}], "nextSyncToken": "S1"}),
        ]
    )
    now = datetime(2026, 10, 30, 12, tzinfo=UTC)
    out = await cal.list_changes("a@example.com", time_min=now)
    assert [i["id"] for i in out.items] == ["1", "2"]
    assert out.next_sync_token == "S1"
    first = route.calls[0].request.url.params
    assert first["timeMin"] == "2026-10-30T12:00:00Z"
    assert first["singleEvents"] == "false", "a series must arrive as one event"
    assert first["showDeleted"] == "true"
    assert "syncToken" not in first
    assert route.calls[1].request.url.params["pageToken"] == "p2"
    assert imp.asked == [("a@example.com", [CALENDAR_SCOPE])] * 2


@respx.mock
async def test_incremental_sync_sends_only_the_token(client):
    cal, _ = client
    route = respx.get(EVENTS).mock(
        return_value=httpx.Response(200, json={"items": [], "nextSyncToken": "S2"})
    )
    out = await cal.list_changes("a@example.com", sync_token="S1")
    params = route.calls[0].request.url.params
    assert params["syncToken"] == "S1"
    assert "timeMin" not in params and "timeMax" not in params
    assert out.next_sync_token == "S2"


@respx.mock
async def test_410_is_an_expired_token(client):
    cal, _ = client
    respx.get(EVENTS).mock(return_value=httpx.Response(410, json={"error": {"code": 410}}))
    with pytest.raises(SyncTokenExpired):
        await cal.list_changes("a@example.com", sync_token="old")


@respx.mock
async def test_404_is_an_unavailable_calendar(client):
    cal, _ = client
    respx.get(EVENTS).mock(return_value=httpx.Response(404, text="Not Found"))
    with pytest.raises(CalendarUnavailable):
        await cal.list_changes("a@example.com", sync_token="x")


@respx.mock
async def test_upcoming_window_is_bounded_and_expanded(client):
    cal, _ = client
    route = respx.get(EVENTS).mock(return_value=httpx.Response(200, json={"items": []}))
    now = datetime(2026, 10, 30, 12, tzinfo=UTC)
    await cal.upcoming_instances(
        "a@example.com", time_min=now, time_max=now.replace(hour=13)
    )
    params = route.calls[0].request.url.params
    assert params["singleEvents"] == "true"
    assert params["timeMax"] == "2026-10-30T13:00:00Z", "an unbounded expansion runs forever"


def test_calendar_scope_is_read_only():
    assert CALENDAR_SCOPE == "https://www.googleapis.com/auth/calendar.readonly"
    src = "\n".join(p.read_text() for p in (ROOT / "src/google_reader").glob("*.py"))
    assert "auth/calendar\"" not in src and "calendar.events\"" not in src


async def test_calendar_envelope_carries_the_dedupe_key_and_no_content():
    from google_reader.publisher import Publisher

    items: list = []
    pub = Publisher.__new__(Publisher)
    pub._topic = "projects/p/topics/calendar-ingested"
    pub._compress_above = 64

    async def capture(batch):
        items.extend(batch)
        return len(batch)

    pub._publish = capture
    item = {
        "id": "e1",
        "iCalUID": "e1@google.com",
        "summary": "Secret plans",
        "description": "x" * 500,
        "start": {"dateTime": "2026-11-04T13:00:00Z"},
        "end": {"dateTime": "2026-11-04T14:00:00Z"},
    }
    snap = ce.snapshot(item, "example.com", 1000)
    rec = ce.record(kind="created", item=item, key="e1@google.com", ical_uid="e1@google.com",
                    old=None, new=snap, mailbox="a@example.com", domain="example.com",
                    max_chars=1000)
    await pub.publish_calendar([rec])
    data, attrs = items[0]
    assert attrs["kind"] == "created"
    assert attrs["event_key"] == ce.key_hash("e1@google.com")
    assert attrs["content_encoding"] == "gzip"
    assert "Secret" not in json.dumps(attrs)
    assert json.loads(gzip.decompress(data))["title"] == "Secret plans"


# -- the rename (readers/email -> readers/google, email_reader -> google_reader) ---


def test_dockerfile_starts_the_renamed_package():
    cmd = (ROOT / "Dockerfile").read_text()
    target = re.search(r"uvicorn (\S+):app", cmd).group(1)
    assert target == "google_reader.app"
    import importlib

    assert hasattr(importlib.import_module(target), "app")


def test_packaging_and_deploy_scripts_point_at_the_new_paths():
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'name = "google-reader"' in pyproject
    assert 'packages = ["src/google_reader"]' in pyproject
    verify = (ROOT / "deploy/99_verify.sh").read_text()
    path = re.search(r"/src/(\w+)/config\.py", verify).group(1)
    assert (ROOT / "src" / path / "config.py").exists()


def test_deployed_resource_names_are_unchanged():
    """Code renamed, live GCP resources not (a renamed one is a new one)."""
    env = (ROOT / "deploy/env.sh").read_text()
    for kept in (
        'SERVICE_NAME="${SERVICE_NAME:-mailgraph-ingest}"',
        'READER_SA="mail-reader"',
        'RUNNER_SA="mailgraph-runner"',
        'INGESTED_TOPIC="message-ingested"',
        'GMAIL_TOPIC="gmail-changes"',
    ):
        assert kept in env, kept
    schedulers = (ROOT / "deploy/50_schedulers.sh").read_text()
    assert '"mailgraph-watch-renew"' in schedulers
    assert '"mailgraph-calendar-sync"' in schedulers


def test_no_reference_to_the_old_paths_is_left_in_the_repository():
    import subprocess

    repo = ROOT.parents[1]
    try:
        files = subprocess.run(
            ["git", "ls-files"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    stale = []
    for name in files:
        p = repo / name
        # name the old paths as history; lockfiles are generated.
        # This file names them too: it is the check.
        if p.name in {"decisions.md", "uv.lock"} or not p.is_file():
            continue
        if p.resolve() == Path(__file__).resolve():
            continue
        try:
            text = p.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        if "readers/email" in text or "email_reader" in text:
            stale.append(name)
    assert stale == []


def test_rerunning_pubsub_does_not_impose_an_org_policy_by_default():
    """30_pubsub.sh is re-run to create calendar-ingested. It must not, on the way,
    set domain-restricted sharing on the graph project (none is set there today),
    which would also block later grants to Google's service agents."""
    script = (ROOT / "deploy/30_pubsub.sh").read_text()
    guard = script.index('if [[ "${APPLY_ORG_POLICY:-false}" == "true" ]]')
    assert guard < script.index("gcloud org-policies set-policy")


def test_the_calendar_api_is_among_the_identity_apis():
    apis = (ROOT / "deploy/10_apis.sh").read_text()
    head = apis[apis.index("IDENTITY_APIS=(") : apis.index(")", apis.index("IDENTITY_APIS=("))]
    assert "calendar-json.googleapis.com" in head
