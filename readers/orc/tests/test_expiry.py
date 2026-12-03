"""ORC's expiry register: the client's contract checks and the record."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx
from conftest import BASE, UNDATED_ITEM, expiry_item, expiry_report

from orc_reader.orc import Orc, OrcError, OrcNotFound
from orc_reader.record import EXPIRY_KIND, build_expiry_record

URL = f"{BASE}/api/admin/expiry-register"
AT = datetime(2027, 6, 18, 9, 25, tzinfo=UTC)


def read(body: dict | httpx.Response):
    answer = body if isinstance(body, httpx.Response) else httpx.Response(200, json=body)
    with respx.mock:
        route = respx.get(URL).mock(return_value=answer)
        with Orc(BASE, "pat") as orc:
            result = orc.expiry_register()
    return route, result


def test_reads_the_register_as_a_platform_admin():
    route, (header, rows) = read(expiry_report(expiry_item(), expiry_item(UNDATED_ITEM)))
    assert route.calls[0].request.headers["authorization"] == "Bearer pat"
    assert header == {"renewed_by": "ORC Platform Support", "warn_days": 30, "today": "2027-06-18",
                      "needs_attention": 2}
    assert [r["id"] for r in rows] == ["domain-example-com", "example-service-key"]


def test_an_orc_before_the_register_is_not_found_not_refused():
    with pytest.raises(OrcNotFound):
        read(httpx.Response(404, text="Not Found"))


def test_a_refusal_is_not_retried_and_is_not_absence():
    with respx.mock:
        route = respx.get(URL).mock(return_value=httpx.Response(403, json={"ok": False}))
        with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
            orc.expiry_register()
    assert not isinstance(error.value, OrcNotFound)
    assert route.call_count == 1


@pytest.mark.parametrize("broken", [
    {"drop": "status"},
    {"drop": "expires_on"},
    {"set": {"status": None}},
    {"set": {"renewal": None}},
    {"set": {"status": "soon"}},
    {"set": {"status": "due", "days_left": None}},
    {"set": {"status": "expired", "expires_on": None}},
])
def test_an_item_outside_the_contract_fails_loudly(broken):
    bad = expiry_item()
    if "drop" in broken:
        del bad[broken["drop"]]
    bad.update(broken.get("set", {}))
    with pytest.raises(OrcError, match="nothing is published"):
        read(expiry_report(expiry_item(), bad))


@pytest.mark.parametrize("key", ["renewed_by", "warn_days", "today", "needs_attention", "items"])
def test_a_report_without_its_header_fails_loudly(key):
    body = expiry_report(expiry_item())
    del body[key]
    with pytest.raises(OrcError):
        read(body)


@pytest.mark.parametrize("header", [{"today": None}, {"today": "18 Jun 2027"},
                                    {"needs_attention": None}, {"warn_days": "30"}])
def test_a_header_of_the_wrong_shape_fails_loudly(header):
    body = expiry_report(expiry_item())
    body.update(header)
    with pytest.raises(OrcError, match="nothing is published"):
        read(body)


def test_null_dates_on_an_undated_item_are_values_not_gaps():
    _, (_, rows) = read(expiry_report(expiry_item(UNDATED_ITEM)))
    assert rows[0]["expires_on"] is None and rows[0]["days_left"] is None


def test_the_record_carries_orcs_figures_and_the_platform_uid():
    header = {"renewed_by": "ORC Platform Support", "warn_days": 30, "today": "2027-06-18",
              "needs_attention": 1}
    record = build_expiry_record(expiry_item(), header, "orc.example.com", "opsway", AT)
    assert record["kind"] == EXPIRY_KIND
    assert record["platform_uid"] == "osnova:opsway:platform:orc.example.com"
    assert (record["item_id"], record["status"], record["days_left"], record["expires_on"]) == (
        "domain-example-com", "due", 30, "2027-07-18")
    assert (record["warn_days"], record["today"], record["renewed_by"]) == (
        30, "2027-06-18", "ORC Platform Support")
    assert record["observed_at"] == AT.isoformat()
