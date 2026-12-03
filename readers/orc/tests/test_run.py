"""A run: read, publish what is in scope, and the same report twice publishes the same records."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx
from conftest import (
    BASE,
    UNDATED_ITEM,
    expiry_item,
    expiry_report,
    report,
    row,
    token_report,
    token_row,
)

from orc_reader.config import Settings
from orc_reader.orc import Orc, OrcError
from orc_reader.publisher import MemorySink
from orc_reader.run import (
    EXPIRY_REPORT_ABSENT,
    EXPIRY_REPORT_READ,
    TOKEN_REPORT_ABSENT,
    TOKEN_REPORT_READ,
    run,
)

URL = f"{BASE}/api/admin/ai-usage"
TOKEN_URL = f"{BASE}/api/admin/token-expiry"
EXPIRY_URL = f"{BASE}/api/admin/expiry-register"
# What an ORC without the token report answers.
NOT_YET = httpx.Response(404, text="Not Found")
NO_EXPIRY = {"expiry_report": EXPIRY_REPORT_ABSENT}
NO_TOKENS = {"token_report": TOKEN_REPORT_ABSENT, **NO_EXPIRY}
ON_OWN_KEY = {"org_id": "11111111-2222-4333-8444-555555555555", "organization": "Own Key Ltd",
              "trial_end__ends_on": None, "trial_end__days_left": None,
              "trial_cap__cap_usd": None, "flags__on_opsway_key": False}


def poll(at: datetime, *rows: dict, tokens: httpx.Response = NOT_YET,
         expiry: httpx.Response = NOT_YET) -> tuple[dict, MemorySink]:
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report(*rows)))
        respx.get(TOKEN_URL).mock(return_value=tokens)
        respx.get(EXPIRY_URL).mock(return_value=expiry)
        with Orc(BASE, "pat") as orc:
            counts = run(orc, sink, "orc.example.com", "opsway", now=at)
    return counts, sink


def test_publishes_the_organizations_in_scope():
    counts, sink = poll(datetime(2026, 11, 18, 9, 25, tzinfo=UTC), row(), row(**ON_OWN_KEY))
    assert counts == {"listed": 2, "in_scope": 1, "over": 0, "without_trial": 0, "published": 1,
                      **NO_TOKENS}
    assert [r["organization"] for r in sink.records] == ["Acme Corp"]


def test_counts_what_stands_out():
    over = row(trial_end__days_left=-1, trial_end__ended=True, flags__trial_over=True)
    lasting = row(org_id="22222222-3333-4444-8555-666666666666", trial_end__ends_on=None,
                  trial_end__days_left=None, trial_cap__cap_usd=None,
                  flags__opsway_key_without_trial=True)
    counts, sink = poll(datetime(2026, 11, 18, 9, 25, tzinfo=UTC), over, lasting, row())
    assert counts == {"listed": 3, "in_scope": 3, "over": 1, "without_trial": 1, "published": 3,
                      **NO_TOKENS}
    assert [r["flags"]["trial_over"] for r in sink.records] == [True, False, False]


def test_a_repeated_poll_publishes_the_same_record():
    # Nothing changed in ORC between two hourly runs: the records differ only in when they were
    # read, so every event the connector makes from them has an id Mind has already seen.
    _, first = poll(datetime(2026, 11, 18, 9, 25, tzinfo=UTC), row())
    _, second = poll(datetime(2026, 11, 18, 10, 25, tzinfo=UTC), row())
    a, b = first.records[0], second.records[0]
    assert {k: v for k, v in a.items() if k != "observed_at"} == {
        k: v for k, v in b.items() if k != "observed_at"}


def test_a_broken_contract_publishes_nothing():
    old = row()
    del old["trial_end"]
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report(row(), old)))
        respx.get(TOKEN_URL).mock(return_value=NOT_YET)
        respx.get(EXPIRY_URL).mock(return_value=NOT_YET)
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError):
            run(orc, sink, "orc.example.com", "opsway")
    assert sink.records == []


# --- The token lane ---------------------------------------------------------------

AT = datetime(2026, 11, 20, 9, 25, tzinfo=UTC)
SECOND = "4d3c2b1a-0f9e-4d8c-8b7a-6e5d4c3b2a10"


def tokens(*rows: dict) -> httpx.Response:
    return httpx.Response(200, json=token_report(*rows))


def test_publishes_every_token_in_the_report():
    expired = token_row(token_id=SECOND, days_left=-1, expired=True, newer_token=True)
    counts, sink = poll(AT, row(), tokens=tokens(token_row(), expired))
    assert counts == {"listed": 1, "in_scope": 1, "over": 0, "without_trial": 0, "published": 1,
                      "token_report": TOKEN_REPORT_READ, "tokens_listed": 2, "tokens_expired": 1,
                      "tokens_superseded": 1, "tokens_published": 2, **NO_EXPIRY}
    assert [r["kind"] for r in sink.records] == ["trial", "org_token", "org_token"]


def test_an_orc_without_the_token_report_publishes_the_trials_and_does_not_fail():
    counts, sink = poll(AT, row(), tokens=NOT_YET)
    assert counts["token_report"] == TOKEN_REPORT_ABSENT and counts["published"] == 1
    assert [r["kind"] for r in sink.records] == ["trial"]


def test_a_failing_token_report_still_publishes_the_trials_then_fails_the_run():
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report(row())))
        respx.get(TOKEN_URL).mock(return_value=httpx.Response(403, json={"ok": False}))
        respx.get(EXPIRY_URL).mock(return_value=NOT_YET)
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
            run(orc, sink, "orc.example.com", "opsway", now=AT)
    assert "token-expiry" in str(error.value)
    assert [r["kind"] for r in sink.records] == ["trial"]


def test_a_failing_trial_report_still_publishes_the_tokens_then_fails_the_run():
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(403, json={"ok": False}))
        respx.get(TOKEN_URL).mock(return_value=tokens(token_row()))
        respx.get(EXPIRY_URL).mock(return_value=NOT_YET)
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
            run(orc, sink, "orc.example.com", "opsway", now=AT)
    assert "ai-usage" in str(error.value)
    assert [r["kind"] for r in sink.records] == ["org_token"]


def test_a_broken_token_contract_publishes_no_token():
    broken = token_row()
    del broken["expired"]
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report()))
        respx.get(TOKEN_URL).mock(return_value=tokens(token_row(token_id=SECOND), broken))
        respx.get(EXPIRY_URL).mock(return_value=NOT_YET)
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError):
            run(orc, sink, "orc.example.com", "opsway", now=AT)
    assert sink.records == []


def test_a_repeated_poll_publishes_the_same_token_record():
    _, first = poll(AT, tokens=tokens(token_row()))
    _, second = poll(datetime(2026, 11, 20, 10, 25, tzinfo=UTC), tokens=tokens(token_row()))
    a, b = first.records[0], second.records[0]
    assert {k: v for k, v in a.items() if k != "observed_at"} == {
        k: v for k, v in b.items() if k != "observed_at"}


def test_the_instance_is_the_host_unless_set(monkeypatch: pytest.MonkeyPatch):
    for name in ("ORC_INSTANCE", "ORC_BASE_URL", "ORC_TOKEN", "OSNOVA_INSTANCE"):
        monkeypatch.delenv(name, raising=False)
    url = "https://orc.example.com"

    def settings(**kw) -> Settings:
        return Settings(_env_file=None, osnova_instance="opsway", **kw)

    assert settings(orc_base_url=url).orc_instance == "orc.example.com"
    assert settings(orc_base_url="https://orc.example/").orc_instance == "orc.example"
    assert settings(orc_base_url=url, orc_token=" pat\n").orc_token == "pat"
    assert settings(orc_base_url=url).dry_run is True
    with pytest.raises(ValueError):
        Settings(_env_file=None, osnova_instance="opsway")
    with pytest.raises(ValueError):
        Settings(_env_file=None, orc_base_url=url)


def test_a_lane_that_breaks_unforeseen_still_leaves_the_other_published(monkeypatch):
    # Not ORC's error: a bug, or the topic. The tokens still go, and the run still fails.
    def broken(*_a, **_k):
        raise KeyError("org_id")

    monkeypatch.setattr("orc_reader.run.build_record", broken)
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report(row())))
        respx.get(TOKEN_URL).mock(return_value=tokens(token_row()))
        respx.get(EXPIRY_URL).mock(return_value=NOT_YET)
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
            run(orc, sink, "orc.example.com", "opsway", now=AT)
    assert "trials: KeyError" in str(error.value)
    assert [r["kind"] for r in sink.records] == ["org_token"]


# --- The expiry register lane -----------------------------------------------------


def register(*items: dict) -> httpx.Response:
    return httpx.Response(200, json=expiry_report(*items))


def test_publishes_every_register_item():
    ok = expiry_item(id="domain-opsway-com", name="example.com", status="ok", days_left=2600,
                     expires_on="2034-03-01")
    counts, sink = poll(AT, expiry=register(expiry_item(), expiry_item(UNDATED_ITEM), ok))
    assert {k: counts[k] for k in counts if k.startswith("expiry")} == {
        "expiry_report": EXPIRY_REPORT_READ, "expiry_listed": 3, "expiry_needs_attention": 2,
        "expiry_published": 3}
    assert [r["item_id"] for r in sink.records] == [
        "domain-example-com", "example-service-key", "domain-opsway-com"]


def test_an_orc_without_the_register_does_not_fail_the_run():
    counts, sink = poll(AT, row(), expiry=NOT_YET)
    assert counts["expiry_report"] == EXPIRY_REPORT_ABSENT
    assert [r["kind"] for r in sink.records] == ["trial"]


def test_a_failing_register_still_publishes_the_other_lanes_then_fails_the_run():
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report(row())))
        respx.get(TOKEN_URL).mock(return_value=tokens(token_row()))
        respx.get(EXPIRY_URL).mock(return_value=httpx.Response(403, json={"ok": False}))
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
            run(orc, sink, "orc.example.com", "opsway", now=AT)
    assert "expiry-register" in str(error.value)
    assert [r["kind"] for r in sink.records] == ["trial", "org_token"]


def test_a_failing_token_report_still_publishes_the_register():
    sink = MemorySink()
    with respx.mock:
        respx.get(URL).mock(return_value=httpx.Response(200, json=report()))
        respx.get(TOKEN_URL).mock(return_value=httpx.Response(403, json={"ok": False}))
        respx.get(EXPIRY_URL).mock(return_value=register(expiry_item()))
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError):
            run(orc, sink, "orc.example.com", "opsway", now=AT)
    assert [r["kind"] for r in sink.records] == ["orc_expiry"]
