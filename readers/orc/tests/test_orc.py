"""The ORC client: one GET, the contract checked, refusals never retried."""

from __future__ import annotations

import httpx
import pytest
import respx
from conftest import BASE, TOKEN_ROW, report, row, token_report, token_row

from orc_reader.orc import (
    TOKEN_HORIZON_DAYS,
    TOKEN_NULLABLE,
    TOKEN_REQUIRED,
    Orc,
    OrcError,
    OrcNotFound,
    contract_gaps,
)

URL = f"{BASE}/api/admin/ai-usage"
# The horizons the ORC API offers.
ORC_REPORT_HORIZON_DAYS = (7, 30, 90)


@respx.mock
def test_reads_the_weeks_report_as_a_platform_admin():
    route = respx.get(URL).mock(return_value=httpx.Response(200, json=report(row())))
    with Orc(BASE, "pat") as orc:
        rows = orc.ai_usage()
    assert len(rows) == 1 and rows[0]["organization"] == "Acme Corp"
    request = route.calls[0].request
    assert request.method == "GET" and request.url.params["days"] == "7"
    assert request.headers["authorization"] == "Bearer pat"


@respx.mock
def test_an_orc_before_the_trials_last_day_fails_and_says_why():
    # ORC on main today: no trial_end, no trial_over, the flag under its old name.
    old = row()
    del old["trial_end"]
    del old["flags"]["trial_over"]
    old["flags"]["opsway_key_without_trial_cap"] = old["flags"].pop("opsway_key_without_trial")
    respx.get(URL).mock(return_value=httpx.Response(200, json=report(old)))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
        orc.ai_usage()
    assert "predates the trial's last day" in str(error.value)
    assert "trial_end.days_left" in str(error.value) and "flags.trial_over" in str(error.value)


def test_null_is_a_value_and_absent_is_a_gap():
    assert contract_gaps([row(trial_end={"ends_on": None, "days_left": None, "ended": False},
                              trial_cap={"cap_usd": None, "used_usd": 0, "reached": False})]) == []
    assert contract_gaps([row(flags={"trial_over": False})]) == [
        "flags.on_opsway_key", "flags.opsway_key_without_trial"]


@respx.mock
def test_a_refusal_is_not_retried():
    route = respx.get(URL).mock(return_value=httpx.Response(403, json={"ok": False}))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
        orc.ai_usage()
    assert route.call_count == 1 and "platform admin" in str(error.value)


@respx.mock
def test_ok_false_inside_a_200_is_a_failure_not_an_empty_estate():
    respx.get(URL).mock(return_value=httpx.Response(200, json={"ok": False, "error": "x"}))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError):
        orc.ai_usage()


@respx.mock
def test_a_hiccup_is_retried():
    route = respx.get(URL).mock(side_effect=[httpx.Response(503), httpx.ConnectError("x"),
                                             httpx.Response(200, json=report(row()))])
    with Orc(BASE, "pat") as orc:
        assert len(orc.ai_usage()) == 1
    assert route.call_count == 3


def test_no_token_no_client():
    with pytest.raises(OrcError):
        Orc(BASE, "")


# --- The org-token expiry report -------------------------------------------------

TOKEN_URL = f"{BASE}/api/admin/token-expiry"


@respx.mock
def test_reads_the_token_report_for_a_week():
    route = respx.get(TOKEN_URL).mock(
        return_value=httpx.Response(200, json=token_report(token_row())))
    with Orc(BASE, "pat") as orc:
        horizon, rows = orc.token_expiry()
    assert horizon == TOKEN_HORIZON_DAYS and rows[0]["token_id"] == TOKEN_ROW["token_id"]
    request = route.calls[0].request
    assert request.method == "GET" and request.url.params["days"] == str(TOKEN_HORIZON_DAYS)
    assert request.headers["authorization"] == "Bearer pat"


@respx.mock
def test_the_horizon_is_the_one_orc_answered_with():
    # ORC answers a horizon it does not offer with its default; the record says what it got.
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(
        200, json=token_report(token_row(), horizon_days=30)))
    with Orc(BASE, "pat") as orc:
        horizon, _ = orc.token_expiry()
    assert horizon == 30


def test_the_horizon_is_one_orc_offers():
    # Any other value, ORC answers with 30.
    assert TOKEN_HORIZON_DAYS in ORC_REPORT_HORIZON_DAYS


@respx.mock
def test_an_orc_before_the_token_report_is_not_found_not_refused():
    route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(404, text="Not Found"))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcNotFound):
        orc.token_expiry()
    assert route.call_count == 1


@respx.mock
def test_a_token_report_refusal_is_not_retried_and_is_not_absence():
    route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(
        403, json={"ok": False, "error": "forbidden",
                   "message": "Only a platform admin may read the token expiry report."}))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
        orc.token_expiry()
    assert route.call_count == 1 and not isinstance(error.value, OrcNotFound)


@respx.mock
def test_a_token_row_missing_a_field_fails_loudly():
    broken = token_row()
    del broken["newer_token"]
    del broken["organization"]["name"]
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=token_report(broken)))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
        orc.token_expiry()
    assert "newer_token" in str(error.value) and "organization.name" in str(error.value)


def test_no_environment_and_no_tenant_are_values_not_gaps():
    rows = [token_row(infrastructure=None, tenant=None)]
    assert contract_gaps(rows, TOKEN_REQUIRED, TOKEN_NULLABLE) == []
    half = token_row()
    del half["infrastructure"]["url"]
    assert contract_gaps([half], TOKEN_REQUIRED, TOKEN_NULLABLE) == ["infrastructure.url"]
    absent = token_row()
    del absent["tenant"]
    # Null is a value; absent is a gap, and so is every field beneath it.
    assert contract_gaps([absent], TOKEN_REQUIRED, TOKEN_NULLABLE) == [
        "tenant", "tenant.id", "tenant.name"]


@respx.mock
def test_a_null_where_orc_promises_a_value_fails_loudly():
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(
        200, json=token_report(token_row(days_left=None))))
    with Orc(BASE, "pat") as orc, pytest.raises(OrcError) as error:
        orc.token_expiry()
    assert "days_left (null)" in str(error.value)
