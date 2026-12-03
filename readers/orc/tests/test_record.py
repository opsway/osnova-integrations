"""What the reader publishes per organization, and which organizations."""

from __future__ import annotations

from datetime import UTC, datetime

from conftest import ENV, ORG, TENANT, TOKEN, TOKEN_ROW, row, token_row

from orc_reader.record import TOKEN_KIND, build_record, build_token_record, in_scope

NOW = datetime(2026, 11, 18, 9, 25, tzinfo=UTC)


def test_in_scope_is_a_trial_or_opsways_key_without_one():
    no_trial = {"trial_end__ends_on": None, "trial_end__days_left": None,
                "trial_cap__cap_usd": None}
    assert in_scope(row())
    assert in_scope(row(trial_end__ends_on=None, trial_end__days_left=None))  # a cap only
    assert in_scope(row(trial_cap__cap_usd=None))  # a last day only
    assert in_scope(row(trial_cap__cap_usd=0))  # a cap of nothing is still a cap
    assert in_scope(row(**no_trial, flags__opsway_key_without_trial=True))
    assert not in_scope(row(**no_trial))  # on its own key: not this lane's business


def test_the_record():
    r = build_record(row(), "orc.example.com", 7, NOW)
    assert r["org_uid"] == f"orc:orc.example.com:org:{ORG}"
    assert r["tenant_uid"] == f"orc:orc.example.com:tenant:{TENANT}"
    assert r["trial_end"] == {"ends_on": "2026-11-25", "days_left": 7, "ended": False}
    assert r["trial_cap"] == {"cap_usd": 50.0, "used_usd": 10.5, "remaining_usd": 39.5,
                              "reached": False}
    assert r["flags"]["trial_over"] is False
    assert r["own_keys"] == {"org_key": False, "members_with_personal_key": 2}
    assert r["day"] == "2026-11-18" and r["observed_at"] == NOW.isoformat()


def test_days_left_goes_as_orc_counted_it():
    # Nothing here derives a count from the date: ORC's database owns it.
    r = build_record(row(trial_end__ends_on="2027-01-01", trial_end__days_left=7),
                     "orc.example.com", 7, NOW)
    assert r["trial_end"]["days_left"] == 7


def test_the_day_is_polands():
    # 23:30 UTC on the 18th is already the 19th in Warsaw.
    late = datetime(2026, 11, 18, 23, 30, tzinfo=UTC)
    assert build_record(row(), "orc.example.com", 7, late)["day"] == "2026-11-19"


def test_no_person_and_no_secret():
    r = build_record(row(credentials={"org_key": {"kind": "api_key", "provider": "anthropic",
                                                  "set_at": "2026-11-01T00:00:00Z"},
                                      "members_with_personal_key": None, "members": None}),
                     "orc.example.com", 7, NOW)
    assert r["own_keys"] == {"org_key": True, "members_with_personal_key": None}
    assert "credentials" not in r and "window" not in r and "to_date" not in r


def test_no_tenant():
    r = build_record(row(tenant_id=None, tenant=None), "orc.example.com", 7, NOW)
    assert r["tenant_uid"] is None


# --- Org tokens ------------------------------------------------------------------

def test_the_token_record():
    r = build_token_record(token_row(), "orc.example.com", 7, NOW)
    assert r["kind"] == TOKEN_KIND and r["token_id"] == TOKEN
    assert r["org_uid"] == f"orc:orc.example.com:org:{ORG}"
    assert r["tenant_uid"] == f"orc:orc.example.com:tenant:{TENANT}"
    # sync/orc's environment uid: orc:<instance>:odoo-env:<infrastructures.id>.
    assert r["environment"] == {"id": ENV, "uid": f"orc:orc.example.com:odoo-env:{ENV}",
                                "name": "Acme production", "url": "https://acme.odoo.com"}
    assert (r["token_name"], r["token_label"]) == ("acme-prod addon", "rotated by Platform Support")
    assert r["expires_at"] == TOKEN_ROW["expires_at"] and r["last_used"] == TOKEN_ROW["last_used"]
    assert (r["days_left"], r["expired"], r["newer_token"]) == (6, False, False)
    assert r["horizon_days"] == 7 and r["observed_at"] == NOW.isoformat()


def test_days_left_and_expired_go_as_orc_counted_them():
    # ORC's database decides, on its own clock: an expiry tomorrow that ORC calls expired is.
    r = build_token_record(token_row(expires_at="2026-11-19T09:00:00.000Z", days_left=-1,
                                     expired=True), "orc.example.com", 7, NOW)
    assert (r["days_left"], r["expired"]) == (-1, True)


def test_no_environment_and_no_tenant():
    r = build_token_record(token_row(infrastructure=None, tenant=None, label=None,
                                     last_used=None), "orc.example.com", 7, NOW)
    assert r["environment"] is None and r["tenant_uid"] is None and r["tenant"] is None
    assert r["token_label"] is None and r["last_used"] is None
