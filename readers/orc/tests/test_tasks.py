"""orc-task-reader: ORC's task events feed, every row published, the cursor moved only after."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from conftest import BASE, ENV, ORG, ROOM, TASK_EVENT, task_event, task_page

from orc_reader.__main__ import main
from orc_reader.config import Settings
from orc_reader.cursor import CursorConflict, GcsCursor, MemoryCursor, decode, encode
from orc_reader.orc import TASK_MAX_LIMIT, CursorExpired, Orc, OrcError
from orc_reader.publisher import MemorySink
from orc_reader.record import TASK_KIND, build_task_record, encode_room_id, room_uid
from orc_reader.tasks import run_tasks

URL = f"{BASE}/api/admin/task-events"
AT = datetime(2026, 12, 4, 10, 16, tzinfo=UTC)
INSTANCE = "orc.test"


def feed(*answers: dict[str, Any] | httpx.Response) -> respx.Route:
    """The feed answering each request with the next answer, in order."""
    return respx.get(URL).mock(side_effect=[
        a if isinstance(a, httpx.Response) else httpx.Response(200, json=a) for a in answers])


def after_of(route: respx.Route) -> list[str | None]:
    return [c.request.url.params.get("after") for c in route.calls]


def tasks(cursor: MemoryCursor, sink: MemorySink | None = None, **kw: Any) -> dict[str, Any]:
    with Orc(BASE, "pat") as orc:
        return run_tasks(orc, sink if sink is not None else MemorySink(), cursor, INSTANCE,
                         now=AT, **kw)


# --- the client ------------------------------------------------------------------------


@respx.mock
def test_reads_a_page_after_the_cursor_as_a_platform_admin():
    route = feed(task_page(task_event(101), next_after=250, head=250))
    with Orc(BASE, "pat") as orc:
        rows, next_after, head = orc.task_events(100, limit=50)
    assert [r["id"] for r in rows] == [101] and (next_after, head) == (250, 250)
    request = route.calls[0].request
    assert request.method == "GET"
    assert dict(request.url.params) == {"after": "100", "limit": "50"}
    assert request.headers["authorization"] == "Bearer pat"


@respx.mock
def test_without_a_cursor_it_asks_where_the_feed_stands():
    route = feed(task_page(next_after=900, head=900))
    with Orc(BASE, "pat") as orc:
        assert orc.task_events(None) == ([], 900, 900)
    assert "after" not in route.calls[0].request.url.params


@respx.mock
def test_null_environment_creator_and_origin_are_values_not_gaps():
    bare = task_event(101, environment=None, creator=None, origin=None, outcome=None,
                      trigger=None, room__jira_issue_key=None)
    feed(task_page(bare, next_after=101, head=101))
    with Orc(BASE, "pat") as orc:
        rows, _, _ = orc.task_events(100, limit=1)
    assert rows == [bare]


@pytest.mark.parametrize("drop", ["outcome", "trigger", "creator", "origin", "environment"])
@respx.mock
def test_a_field_dropped_from_the_row_fails_the_run_loudly(drop):
    row = task_event(101)
    del row[drop]
    feed(task_page(row, next_after=101, head=101))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError, match=drop):
        orc.task_events(100)


@pytest.mark.parametrize("path", [("creator", "email"), ("room", "id"),
                                  ("environment", "organization_id"), ("origin", "client_name")])
@respx.mock
def test_a_nested_field_dropped_fails_too(path):
    row = task_event(101)
    del row[path[0]][path[1]]
    feed(task_page(row, next_after=101, head=101))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError, match=".".join(path)):
        orc.task_events(100)


@pytest.mark.parametrize(("over", "gap"), [
    ({"creator__email": None}, "creator.email"),
    ({"creator__email": " "}, "creator.email"),
    ({"room__id": "AbC:matrix.orc.example.com"}, "room.id"),
    ({"room__id": None}, "room"),
])
@respx.mock
def test_what_the_record_is_built_from_is_checked_before_anything_is_published(over, gap):
    feed(task_page(task_event(101, **over), next_after=101, head=101))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError, match=gap):
        orc.task_events(100)


@respx.mock
def test_a_cursor_that_is_not_an_event_id_fails():
    feed({"ok": True, "events": [], "next_after": "250", "head": 250})
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError, match="next_after"):
        orc.task_events(100)


@respx.mock
def test_rows_out_of_order_or_at_the_cursor_fail():
    feed(task_page(task_event(103), task_event(102), next_after=103, head=103),
         task_page(task_event(100), next_after=100, head=100))
    with Orc(BASE, "pat") as orc:
        with pytest.raises(OrcError, match="out of id order"):
            orc.task_events(100)
        with pytest.raises(OrcError, match="out of id order"):
            orc.task_events(100)


@respx.mock
def test_an_expired_cursor_carries_head_and_the_floor():
    feed(httpx.Response(410, json={"ok": False, "error": "cursor_expired",
                                   "message": "…", "oldest_available_after": 5000,
                                   "head": 9000}))
    with Orc(BASE, "pat") as orc, pytest.raises(CursorExpired) as gone:
        orc.task_events(100)
    assert (gone.value.after, gone.value.oldest_available_after, gone.value.head) == \
        (100, 5000, 9000)


@respx.mock
def test_any_other_410_is_a_plain_failure_not_a_reset():
    feed(httpx.Response(410, json={"ok": False, "error": "gone"}))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as failed:
        orc.task_events(100)
    assert not isinstance(failed.value, CursorExpired)


@respx.mock
def test_a_refusal_is_not_retried():
    route = feed(httpx.Response(403, json={"ok": False, "error": "forbidden"}))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError, match="platform admin"):
        orc.task_events(100)
    assert route.call_count == 1


def test_a_limit_above_orcs_maximum_is_refused_here():
    with Orc(BASE, "pat") as orc, pytest.raises(ValueError):
        orc.task_events(100, limit=TASK_MAX_LIMIT + 1)


# --- the record ------------------------------------------------------------------------


def test_the_room_id_is_encoded_as_orc_encodes_it_for_its_engine():
    assert encode_room_id("!AbC:matrix.orc.example.com") == "AbC_matrix.orc.example.com"
    # Only the first `:`; a port stays as it is.
    assert encode_room_id("!AbC:host:8448") == "AbC_host:8448"
    with pytest.raises(ValueError):
        encode_room_id("AbC:host")


def test_a_record_is_the_row_with_this_lanes_uids():
    # The whole record, every key: connectors/osnova's tests copy this shape (test_orc.py,
    # `task()`), so a key renamed or dropped here must fail here.
    assert build_task_record(TASK_EVENT, INSTANCE, AT) == {
        "schema_version": 1,
        "kind": TASK_KIND,
        "instance": INSTANCE,
        "event_id": 101,
        "created_at": "2026-12-04T10:15:30.000Z",
        "outcome": "completed",
        "turn_id": TASK_EVENT["turn_id"],
        "trigger": "message",
        "room": {"id": ROOM,
                 "uid": "orc:orc.test:task:AbCdEfGhIjKlMn_matrix.orc.example.com",
                 "jira_issue_key": "NEX-42"},
        "environment": {"id": ENV, "uid": f"orc:orc.test:odoo-env:{ENV}",
                        "name": "Nexorium/Staging", "org_id": ORG,
                        "org_uid": f"orc:orc.test:org:{ORG}", "organization": "Nexorium"},
        "creator": {"email": "anna@example.com", "directory_id": "dir-anna"},
        "origin": {"client_id": "client-bob",
                   "client_name": "Bob — personal business assistant"},
        "observed_at": AT.isoformat(),
    }
    assert room_uid(INSTANCE, ROOM) == "orc:orc.test:task:AbCdEfGhIjKlMn_matrix.orc.example.com"


def test_nulls_go_as_they_came():
    r = build_task_record(task_event(7, environment=None, creator=None, origin=None),
                          INSTANCE, AT)
    assert (r["environment"], r["creator"], r["origin"]) == (None, None, None)
    no_org = build_task_record(task_event(8, environment__organization_id=None,
                                          environment__organization=None), INSTANCE, AT)
    assert no_org["environment"]["org_uid"] is None


# --- the cursor -------------------------------------------------------------------------


def test_the_cursor_codec_refuses_what_it_does_not_know():
    assert decode(encode(42)) == 42
    with pytest.raises(ValueError):
        decode(b'{"schema_version": 2, "after": 42}')
    with pytest.raises(ValueError):
        decode(b'{"schema_version": 1, "after": "42"}')


def test_a_dry_run_keeps_a_cursor_of_its_own():
    s = Settings(orc_base_url="https://orc.test", osnova_instance="example",
                 task_state_object="orc-task-reader/cursor.json")
    assert s.task_dry_run_object == "orc-task-reader/cursor.dry-run.json"
    with pytest.raises(ValueError):
        Settings(orc_base_url="https://orc.test", osnova_instance="example", task_limit=501)


# --- a run ------------------------------------------------------------------------------


@respx.mock
def test_no_cursor_starts_at_head_and_sends_nothing_older():
    # Acceptance 8: with the cursor object deleted, the reader starts at head.
    route = feed(task_page(next_after=9000, head=9000))
    cursor, sink = MemoryCursor(), MemorySink()
    counts = tasks(cursor, sink)
    assert after_of(route) == [None]
    assert cursor.after == 9000 and sink.records == []
    assert counts["started_at_head"] and counts["cursor_to"] == 9000


@respx.mock
def test_every_row_is_published_whoever_opened_the_room():
    # Acceptance 9: a row the connector drops is still on the topic.
    rows = [task_event(101),
            task_event(102, creator=None),
            task_event(103, creator__email="someone@client.example"),
            task_event(104, origin__client_name="Claude Code"),
            task_event(105, origin=None, environment=None)]
    feed(task_page(*rows, next_after=180, head=180))
    cursor, sink = MemoryCursor(100), MemorySink()
    counts = tasks(cursor, sink)
    assert [r["event_id"] for r in sink.records] == [101, 102, 103, 104, 105]
    assert all(r["kind"] == TASK_KIND for r in sink.records)
    assert counts["published"] == 5 and cursor.after == 180
    assert counts["by_domain"] == {"example.com": 3, "(no creator)": 1, "client.example": 1}
    assert counts["by_client"]["(no client)"] == 1


@respx.mock
def test_full_pages_are_followed_until_a_short_one():
    route = feed(task_page(task_event(101), task_event(102), next_after=102, head=300),
                 task_page(task_event(150), task_event(151), next_after=151, head=300),
                 task_page(task_event(200), next_after=300, head=300))
    cursor, sink = MemoryCursor(100), MemorySink()
    counts = tasks(cursor, sink, limit=2)
    assert after_of(route) == ["100", "102", "151"]
    assert len(sink.records) == 5 and cursor.after == 300
    assert counts["pages"] == 3 and not counts["more"]


@respx.mock
def test_at_most_pages_pages_and_the_rest_waits():
    route = feed(task_page(task_event(101), next_after=101, head=300),
                 task_page(task_event(102), next_after=102, head=300))
    cursor = MemoryCursor(100)
    counts = tasks(cursor, pages=2, limit=1)
    assert route.call_count == 2 and cursor.after == 102 and counts["more"]


@respx.mock
def test_the_cursor_does_not_move_when_publishing_fails():
    class Broken(MemorySink):
        def flush(self) -> None:
            raise RuntimeError("topic gone")

    feed(task_page(task_event(101), next_after=200, head=200))
    cursor = MemoryCursor(100)
    with pytest.raises(RuntimeError):
        tasks(cursor, Broken())
    assert cursor.after == 100 and cursor.saves == 0


@respx.mock
def test_the_cursor_does_not_move_when_a_later_page_fails():
    feed(task_page(task_event(101), next_after=101, head=300),
         httpx.Response(403, json={"ok": False}))
    cursor = MemoryCursor(100)
    with pytest.raises(OrcError):
        tasks(cursor, limit=1)
    assert cursor.after == 100


@respx.mock
def test_a_run_that_failed_publishes_the_same_records_next_time():
    # Acceptance 7, the reader's half: a failed run leaves the cursor, and the next run
    # publishes the same records (the connector's ids name the turn, and Mind ignores a repeat).
    class Broken(MemorySink):
        def flush(self) -> None:
            raise RuntimeError("topic gone")

    page = task_page(task_event(101), task_event(102), next_after=200, head=200)
    feed(page, page)
    cursor, failed, retried = MemoryCursor(100), Broken(), MemorySink()
    with pytest.raises(RuntimeError):
        tasks(cursor, failed)
    tasks(cursor, retried)
    assert failed.records and retried.records == failed.records
    assert cursor.after == 200


@respx.mock
def test_an_expired_cursor_is_a_logged_gap_and_the_run_resumes_from_head():
    route = feed(httpx.Response(410, json={"ok": False, "error": "cursor_expired",
                                           "oldest_available_after": 5000, "head": 9000}),
                 task_page(task_event(9001), next_after=9100, head=9100))
    cursor, sink = MemoryCursor(100), MemorySink()
    counts = tasks(cursor, sink)
    # From head, never from the floor (ADR-126 decision 5).
    assert after_of(route) == ["100", "9000"]
    assert [r["event_id"] for r in sink.records] == [9001]
    assert counts["expired"] and cursor.after == 9100


@respx.mock
def test_a_quiet_feed_writes_nothing():
    feed(task_page(next_after=100, head=100))
    cursor = MemoryCursor(100)
    counts = tasks(cursor)
    assert cursor.saves == 0 and counts["read"] == 0


@respx.mock
def test_a_restored_orc_brings_the_cursor_back_to_head():
    feed(task_page(next_after=80, head=80))
    cursor = MemoryCursor(100)
    tasks(cursor)
    assert cursor.after == 80


class FakeBlob:
    def __init__(self, bucket: FakeBucket, name: str) -> None:
        self.bucket, self.name = bucket, name

    @property
    def generation(self) -> int:
        return self.bucket.objects[self.name][1]

    def download_as_bytes(self, if_generation_match: int) -> bytes:
        data, generation = self.bucket.objects[self.name]
        assert if_generation_match == generation
        return data

    def upload_from_string(self, data: bytes, content_type: str,
                           if_generation_match: int) -> None:
        from google.api_core.exceptions import PreconditionFailed

        current = self.bucket.objects.get(self.name, (b"", 0))[1]
        if if_generation_match != current:
            raise PreconditionFailed("generation mismatch")
        self.bucket.objects[self.name] = (data, current + 1)


class FakeBucket:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {}

    def get_blob(self, name: str) -> FakeBlob | None:
        return FakeBlob(self, name) if name in self.objects else None

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name)


@pytest.fixture
def bucket(monkeypatch) -> FakeBucket:
    from google.cloud import storage

    fake = FakeBucket()

    class Client:
        def __init__(self, project=None) -> None:
            pass

        def bucket(self, name: str) -> FakeBucket:
            return fake

    monkeypatch.setattr(storage, "Client", Client)
    return fake


def test_the_gcs_cursor_is_written_only_over_what_it_read(bucket):
    first = GcsCursor("b", "orc-task-reader/cursor.json")
    assert first.load() is None
    first.save(9000)  # the object did not exist: created
    assert decode(bucket.objects["orc-task-reader/cursor.json"][0]) == 9000
    first.save(9100)  # its own write is the generation it now holds
    second = GcsCursor("b", "orc-task-reader/cursor.json")
    assert second.load() == 9100
    # Two runs that overlap: the one that read before the other wrote cannot move it.
    third = GcsCursor("b", "orc-task-reader/cursor.json")
    third.load()
    second.save(9200)
    with pytest.raises(CursorConflict):
        third.save(9150)
    assert decode(bucket.objects["orc-task-reader/cursor.json"][0]) == 9200


@respx.mock
def test_a_dry_run_never_moves_the_live_cursor(bucket, monkeypatch):
    for key, value in {"ORC_BASE_URL": BASE, "ORC_TOKEN": "pat", "OSNOVA_INSTANCE": "example",
                       "DRY_RUN": "true", "TASK_STATE_BUCKET": "b",
                       "TASK_STATE_OBJECT": "orc-task-reader/cursor.json"}.items():
        monkeypatch.setenv(key, value)
    bucket.objects["orc-task-reader/cursor.json"] = (encode(100), 1)
    feed(task_page(next_after=9000, head=9000))
    assert main(["tasks"]) == 0
    assert decode(bucket.objects["orc-task-reader/cursor.json"][0]) == 100
    assert bucket.objects["orc-task-reader/cursor.json"][1] == 1  # never written
    assert decode(bucket.objects["orc-task-reader/cursor.dry-run.json"][0]) == 9000


@respx.mock
def test_a_cursor_conflict_fails_the_run(bucket, monkeypatch):
    for key, value in {"ORC_BASE_URL": BASE, "ORC_TOKEN": "pat", "OSNOVA_INSTANCE": "example",
                       "DRY_RUN": "true", "TASK_STATE_BUCKET": "b"}.items():
        monkeypatch.setenv(key, value)
    feed(task_page(next_after=9000, head=9000))

    def overlapping(*_: object) -> None:
        raise CursorConflict("another run wrote it")

    monkeypatch.setattr(GcsCursor, "save", overlapping)
    assert main(["tasks"]) == 1


def test_unknown_arguments_are_refused(monkeypatch):
    monkeypatch.setenv("ORC_BASE_URL", "https://orc.test")
    monkeypatch.setenv("OSNOVA_INSTANCE", "example")
    assert main(["everything"]) == 2


@respx.mock
def test_a_dry_run_without_a_bucket_reads_from_head_in_memory(monkeypatch):
    for key, value in {"ORC_BASE_URL": BASE, "ORC_TOKEN": "pat", "OSNOVA_INSTANCE": "example",
                       "DRY_RUN": "true", "TASK_STATE_BUCKET": ""}.items():
        monkeypatch.setenv(key, value)
    published: list[dict] = []
    monkeypatch.setattr(MemorySink, "publish_record", lambda _self, r: published.append(r))
    route = feed(task_page(next_after=9000, head=9000))
    assert main(["tasks"]) == 0
    assert after_of(route) == [None] and published == []


def test_publishing_without_a_bucket_is_refused(monkeypatch):
    for key, value in {"ORC_BASE_URL": BASE, "ORC_TOKEN": "pat", "OSNOVA_INSTANCE": "example",
                       "DRY_RUN": "false", "TOPIC_PROJECT_ID": "example-topics",
                       "TASK_STATE_BUCKET": ""}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("orc_reader.__main__.Publisher", lambda *_: MemorySink())
    assert main(["tasks"]) == 2
