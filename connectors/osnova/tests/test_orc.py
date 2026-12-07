"""readers/orc's trial records as OSNOVA events."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from pydantic import ValidationError

from osnova_connector import orc
from osnova_connector.app import handle
from osnova_connector.config import Settings
from test_connector import OBSERVE, S, push

OURS = {"instance": "opsway", "jira_site": "example", "org_domains": "example.com"}

ORG = "0b9a1c2e-5d4f-4e3a-9b8c-7d6e5f4a3b21"
TENANT = "6f1e2d3c-4b5a-4968-8776-655443322110"


def rec(*, ends_on="2026-11-25", days_left=7, ended=False, cap=50.0, used=10.0, reached=False,
        over=False, without_trial=False, day="2026-11-18", org_key=False, personal=0,
        **more) -> dict:
    """A record as readers/orc's `record.build_record` publishes it."""
    return {
        "schema_version": 1,
        "kind": "trial",
        "instance": "orc.example.com",
        "org_id": ORG,
        "org_uid": f"orc:orc.example.com:org:{ORG}",
        "organization": "Acme Corp",
        "tenant_id": TENANT,
        "tenant_uid": f"orc:orc.example.com:tenant:{TENANT}",
        "tenant": "OpsWay",
        "trial_end": {"ends_on": ends_on, "days_left": days_left, "ended": ended},
        "trial_cap": {"cap_usd": cap, "used_usd": used,
                      "remaining_usd": None if cap is None else max(cap - used, 0.0),
                      "reached": reached},
        "flags": {"trial_over": over, "trial_cap_reached": reached, "trial_ended": ended,
                  "on_opsway_key": True, "opsway_key_without_trial": without_trial},
        "opsway_key": {"first_used_at": "2026-11-04T08:00:00.000Z",
                       "last_used_at": "2026-11-18T09:12:44.000Z",
                       "requests_in_window": 120, "failed_in_window": 0},
        "own_keys": {"org_key": org_key, "members_with_personal_key": personal},
        "window_days": 7,
        "day": day,
        "observed_at": f"{day}T09:25:00+00:00",
        **more,
    }


def kinds(r: dict) -> list[str]:
    return [e["type"] for e in orc.to_events(r)]


def one(r: dict) -> dict:
    events = orc.to_events(r)
    assert len(events) == 1, [e["type"] for e in events]
    return events[0]


class TestThresholds:
    def test_seven_days_before_the_last_day(self):
        e = one(rec(days_left=7))
        assert e["type"] == "trial.ending" and e["source"] == "orc"
        assert e["title"] == ("Acme Corp: the trial on OpsWay's AI key ends in 7 days "
                              "(last day Wed 25 Nov 2026)")
        assert e["id"] == e["episode"] == f"orc:trial:{ORG}:ends:2026-11-25:in:7"
        assert "ORC refuses the turns OpsWay's AI key would pay for" in e["summary"]
        assert e["t"] == "2026-11-18T09:25:00+00:00"

    def test_tomorrow_and_the_last_day(self):
        e = one(rec(days_left=1, ends_on="2026-11-19"))
        assert e["type"] == "trial.ending" and "ends tomorrow" in e["title"]
        assert e["episode"] == f"orc:trial:{ORG}:ends:2026-11-19:in:1"
        e = one(rec(days_left=0, ends_on="2026-11-18"))
        assert e["type"] == "trial.last_day"
        assert e["title"] == "Acme Corp: today is the last day of the trial on OpsWay's AI key"
        assert e["episode"] == f"orc:trial:{ORG}:ends:2026-11-18:in:0"

    def test_every_other_day_is_quiet(self):
        for left in (30, 8, 6, 5, 4, 3, 2, None):
            assert kinds(rec(days_left=left)) == [], left

    def test_days_left_is_orcs_and_never_recomputed(self):
        # ORC's database says 7, whatever the reader's clock and the date would make of it.
        assert kinds(rec(ends_on="2027-03-01", days_left=7)) == ["trial.ending"]
        assert kinds(rec(ends_on="2026-11-25", days_left=6)) == []

    def test_no_last_day_no_threshold(self):
        assert kinds(rec(ends_on=None, days_left=None)) == []

    def test_over_when_the_day_passed(self):
        e = one(rec(days_left=-1, ended=True, over=True))
        assert e["type"] == "trial.over"
        assert e["title"] == ("Acme Corp: the trial on OpsWay's AI key is over "
                              "(its last day, Wed 25 Nov 2026, has passed)")
        assert e["id"] == e["episode"] == f"orc:trial:{ORG}:over:2026-11-25:50.00"
        assert "Now ORC refuses the turns" in e["summary"]

    def test_over_when_the_budget_ran_out(self):
        e = one(rec(days_left=3, used=50.0, reached=True, over=True))
        assert "its budget of $50.00 is used up" in e["title"]
        assert e["episode"] == f"orc:trial:{ORG}:over:2026-11-25:50.00"

    def test_over_silences_the_rest(self):
        # The budget ran out a week before the last day: over, and nothing about the day.
        assert kinds(rec(days_left=7, used=55.0, reached=True, over=True,
                         without_trial=False)) == ["trial.over"]
        assert kinds(rec(days_left=0, used=50.0, reached=True, over=True)) == ["trial.over"]

    def test_budget_at_80_percent(self):
        assert kinds(rec(days_left=20, used=39.99)) == []
        e = one(rec(days_left=20, used=40.0))
        assert e["type"] == "trial.budget"
        assert e["title"] == ("Acme Corp: 80% of the trial budget on OpsWay's AI key used "
                              "($40.00 of $50.00)")
        assert e["id"] == e["episode"] == f"orc:trial:{ORG}:budget:50.00:80"
        assert "80 % notice in the client's room" in e["summary"]

    def test_80_percent_is_counted_in_cents(self):
        assert kinds(rec(days_left=20, cap=0.3, used=0.24)) == ["trial.budget"]

    def test_no_cap_no_budget_event(self):
        assert kinds(rec(days_left=20, cap=None, used=900.0)) == []

    def test_a_threshold_and_the_budget_on_one_day_are_two_events(self):
        assert kinds(rec(days_left=1, used=45.0)) == ["trial.ending", "trial.budget"]

    def test_opsway_key_with_no_trial(self):
        e = one(rec(ends_on=None, days_left=None, cap=None, used=12.5, without_trial=True))
        assert e["type"] == "opsway_key.without_trial"
        assert e["title"] == "Acme Corp: OpsWay's AI key in use with no trial limiting it"
        assert e["episode"] == f"orc:trial:{ORG}:without-trial"
        assert e["id"] == f"orc:trial:{ORG}:without-trial:2026-11-18"
        assert "no cap and no last day limit what it costs" in e["summary"]


class TestEpisodes:
    def test_each_kind_is_its_own_episode(self):
        # "Ends tomorrow" must be a new memory at full push, not the 7-day memory again.
        episodes = {
            one(rec(days_left=7))["episode"],
            one(rec(days_left=1))["episode"],
            one(rec(days_left=0))["episode"],
            one(rec(days_left=-1, ended=True, over=True))["episode"],
            one(rec(days_left=20, used=40.0))["episode"],
            one(rec(ends_on=None, days_left=None, cap=None, without_trial=True))["episode"],
        }
        assert len(episodes) == 6
        assert all(len(e) <= orc.EPISODE_MAX for e in episodes)

    def test_a_new_date_is_a_new_episode(self):
        before = one(rec(days_left=7, ends_on="2026-11-25"))
        after = one(rec(days_left=7, ends_on="2026-12-02"))
        assert before["episode"] != after["episode"] and before["id"] != after["id"]
        over_before = one(rec(days_left=-1, ended=True, over=True, ends_on="2026-11-25"))
        over_after = one(rec(days_left=-1, ended=True, over=True, ends_on="2026-12-02"))
        assert over_before["episode"] != over_after["episode"]

    def test_a_new_cap_is_a_new_episode(self):
        assert (one(rec(days_left=20, used=40.0, cap=50.0))["episode"]
                != one(rec(days_left=20, used=80.0, cap=100.0))["episode"])
        assert (one(rec(days_left=3, used=50.0, cap=50.0, reached=True, over=True))["episode"]
                != one(rec(days_left=3, used=100.0, cap=100.0, reached=True, over=True))["episode"])

    def test_over_is_one_event_whichever_limit_ends_it_and_whenever_seen(self):
        # The budget runs out first; days later the last day passes too: still the same trial over.
        first = one(rec(days_left=3, used=50.0, reached=True, over=True, day="2026-11-22"))
        later = one(rec(days_left=-2, ended=True, used=50.0, reached=True, over=True,
                        day="2026-11-27"))
        assert first["id"] == later["id"] and first["episode"] == later["episode"]

    def test_without_trial_is_reported_daily_as_one_episode(self):
        today = one(rec(ends_on=None, days_left=None, cap=None, without_trial=True))
        tomorrow = one(rec(ends_on=None, days_left=None, cap=None, without_trial=True,
                           day="2026-11-19"))
        assert today["episode"] == tomorrow["episode"]
        assert today["id"] != tomorrow["id"]


class TestRefs:
    def test_the_organization_is_sync_orcs_uid_with_its_name(self):
        e = one(rec(days_left=7))
        assert e["refs"] == [
            {"uid": f"orc:orc.example.com:org:{ORG}", "label": "Acme Corp"},
            {"uid": f"orc:orc.example.com:tenant:{TENANT}", "label": "OpsWay"},
        ]
        assert "people" not in e

    def test_no_tenant_no_tenant_ref(self):
        e = one(rec(days_left=7, tenant_id=None, tenant_uid=None, tenant=None))
        assert [r["uid"] for r in e["refs"]] == [f"orc:orc.example.com:org:{ORG}"]

    def test_the_summary_says_whose_work_stops(self):
        over = {"days_left": -1, "ended": True, "over": True}
        assert "its AI work stops" in one(rec(**over, personal=0))["summary"]
        assert "2 of its members have a personal key" in one(rec(**over, personal=2))["summary"]
        assert "so its turns keep working" in one(rec(**over, org_key=True))["summary"]
        assert "no AI key of its own." in one(rec(**over, personal=None))["summary"]


def mind_that_remembers() -> tuple[respx.Route, set[str]]:
    """Mind's observe as its contract says: an id it has seen is ignored."""
    seen: set[str] = set()

    def answer(request: httpx.Request) -> httpx.Response:
        new = [e["id"] for e in json.loads(request.content)["events"] if e["id"] not in seen]
        seen.update(new)
        return httpx.Response(202, json={"accepted": new})

    return respx.post(OBSERVE).mock(side_effect=answer), seen


class TestPush:
    @respx.mock
    async def test_a_poll_that_finds_nothing_new_makes_no_new_alert(self):
        route, seen = mind_that_remembers()
        record = rec(days_left=1, used=45.0)  # ends tomorrow, and 90 % of the budget used
        assert await handle("orc", push(record), S) == (204, "ingested")
        assert len(seen) == 2
        # The next hourly run reads the same report: the same ids, which Mind ignores.
        later = rec(days_left=1, used=45.0, observed_at="2026-11-18T10:25:00+00:00")
        assert await handle("orc", push(later), S) == (204, "refused")
        assert len(seen) == 2
        assert route.call_count == 4  # both events sent again, both ignored

    @respx.mock
    async def test_a_state_that_lasts_is_presented_again_the_next_day_only(self):
        route, seen = mind_that_remembers()
        lasting = {"ends_on": None, "days_left": None, "cap": None, "without_trial": True}
        await handle("orc", push(rec(**lasting)), S)
        await handle("orc", push(rec(**lasting, observed_at="2026-11-18T23:25:00+00:00")), S)
        assert len(seen) == 1
        await handle("orc", push(rec(**lasting, day="2026-11-19")), S)
        assert len(seen) == 2
        sent = [json.loads(c.request.content)["events"][0] for c in route.calls]
        assert len({e["episode"] for e in sent}) == 1

    @respx.mock
    async def test_nothing_to_say_calls_nobody(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        assert await handle("orc", push(rec(days_left=20)), S) == (204, "no event")
        assert await handle("orc", push({"org_id": ORG}), S) == (204, "not an ORC record")
        assert route.call_count == 0

    @respx.mock
    async def test_mind_down_is_a_retry(self):
        respx.post(OBSERVE).mock(return_value=httpx.Response(503))
        status, _ = await handle("orc", push(rec(days_left=7)), S)
        assert status == 503


# --- Org tokens close to expiry ---------------------------------------------------

TOKEN = "fake-token-0001"
ENV = "9e8d7c6b-5a49-4382-a716-152433425160"
EXPIRES = "2026-11-26T14:00:00.000Z"
TOKEN_ID = f"orc:org-token:{TOKEN}:expires:{EXPIRES}"


def tok(*, days_left=6, expired=False, newer_token=False, expires_at=EXPIRES, env=True,
        observed_at="2026-11-20T09:25:00+00:00", **more) -> dict:
    """A record as readers/orc's `record.build_token_record` publishes it."""
    return {
        "schema_version": 1,
        "kind": "org_token",
        "instance": "orc.example.com",
        "token_id": TOKEN,
        "token_name": "acme-prod addon",
        "token_label": "rotated by Platform Support",
        "expires_at": expires_at,
        "days_left": days_left,
        "expired": expired,
        "last_used": "2026-11-20T08:59:12.000Z",
        "newer_token": newer_token,
        "environment": ({"id": ENV, "uid": f"orc:orc.example.com:odoo-env:{ENV}",
                         "name": "Acme production", "url": "https://acme.odoo.com"}
                        if env else None),
        "org_id": ORG,
        "org_uid": f"orc:orc.example.com:org:{ORG}",
        "organization": "Acme Corp",
        "tenant_id": TENANT,
        "tenant_uid": f"orc:orc.example.com:tenant:{TENANT}",
        "tenant": "OpsWay",
        "horizon_days": 7,
        "observed_at": observed_at,
        **more,
    }


def tok_one(r: dict, superseded: str = orc.SUPERSEDED_LOW) -> dict:
    events = orc.token_events(r, superseded)
    assert len(events) == 1, [e["type"] for e in events]
    return events[0]


class TestTokenThresholds:
    def test_within_a_week(self):
        e = tok_one(tok(days_left=6))
        assert e["type"] == orc.TOKEN_EXPIRING_TYPE and e["source"] == "orc"
        assert e["id"] == e["episode"] == f"{TOKEN_ID}:in:7"
        assert e["title"] == ("Acme Corp: the ORC org token for Acme production expires in "
                              "6 days (Thu 26 Nov 2026 14:00 UTC)")
        assert "ORC refuses the environment's addon" in e["summary"]
        assert "importance" not in e  # Mind scores it
        assert e["t"] == "2026-11-20T09:25:00+00:00"

    def test_within_two_days_and_within_one(self):
        assert tok_one(tok(days_left=1))["id"] == f"{TOKEN_ID}:in:1"
        assert "expires in 1 day " in tok_one(tok(days_left=1))["title"]
        e = tok_one(tok(days_left=0))
        assert e["id"] == f"{TOKEN_ID}:in:1" and "expires within 24 hours" in e["title"]

    def test_expired(self):
        e = tok_one(tok(days_left=-1, expired=True))
        assert e["type"] == orc.TOKEN_EXPIRED_TYPE
        assert e["id"] == e["episode"] == f"{TOKEN_ID}:expired"
        assert e["title"] == ("Acme Corp: the ORC org token for Acme production has expired "
                              "(Thu 26 Nov 2026 14:00 UTC)")
        assert "Expired: Thu 26 Nov 2026 14:00 UTC" in e["summary"]

    def test_expired_is_orcs_word_not_days_left(self):
        # ORC's `expired` at the very instant of expiry, while `days_left` is still 0.
        assert tok_one(tok(days_left=0, expired=True))["id"] == f"{TOKEN_ID}:expired"

    def test_the_smallest_threshold_reached_not_the_day_it_is_crossed(self):
        # A run that missed the day it crossed 7 still sends the 7-day alert.
        for left in (7, 6, 5, 4, 3, 2):
            assert tok_one(tok(days_left=left))["id"] == f"{TOKEN_ID}:in:7", left
        for left in (1, 0):
            assert tok_one(tok(days_left=left))["id"] == f"{TOKEN_ID}:in:1", left

    def test_further_out_is_quiet(self):
        # A wider horizon than the reader asks for lists tokens no alert is due for yet.
        for left in (8, 29):
            assert orc.token_events(tok(days_left=left)) == [], left

    def test_days_left_is_orcs_and_never_recomputed(self):
        # The expiry is weeks away by the date; ORC's database says 1: it is 1.
        assert tok_one(tok(days_left=1, expires_at="2027-03-01T00:00:00.000Z"))["id"].endswith(
            ":in:1")

    def test_each_threshold_is_its_own_episode(self):
        episodes = {tok_one(tok(days_left=d, expired=x))["episode"]
                    for d, x in ((6, False), (1, False), (-1, True))}
        assert len(episodes) == 3
        assert all(len(e) <= orc.EPISODE_MAX for e in episodes)

    def test_a_moved_expiry_is_a_new_fact(self):
        later = "2026-12-26T14:00:00.000Z"
        assert tok_one(tok(days_left=6))["id"] != tok_one(tok(days_left=6, expires_at=later))["id"]


class TestSupersededTokens:
    def test_low_is_the_default_and_sent_with_low_importance(self):
        assert S.orc_superseded_tokens == orc.SUPERSEDED_LOW
        e = tok_one(tok(days_left=6, newer_token=True))
        assert e["importance"] == orc.SUPERSEDED_IMPORTANCE
        assert e["title"].endswith(f"({orc.SUPERSEDED_NOTE})")
        assert "probably been rotated already" in e["summary"]
        # The same fact under the same id, whichever priority: Mind still keeps one.
        assert e["id"] == f"{TOKEN_ID}:in:7"

    def test_drop_sends_nothing_about_them_and_still_everything_else(self):
        assert orc.token_events(tok(days_left=6, newer_token=True), orc.SUPERSEDED_DROP) == []
        assert orc.token_events(tok(days_left=-1, expired=True, newer_token=True),
                                orc.SUPERSEDED_DROP) == []
        assert len(orc.token_events(tok(days_left=6), orc.SUPERSEDED_DROP)) == 1

    def test_an_unknown_setting_is_refused(self):
        with pytest.raises(ValueError):
            orc.token_events(tok(), "quiet")

    def test_the_setting_comes_from_the_environment(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ORC_SUPERSEDED_TOKENS", orc.SUPERSEDED_DROP)
        assert Settings(**OURS).orc_superseded_tokens == orc.SUPERSEDED_DROP
        monkeypatch.setenv("ORC_SUPERSEDED_TOKENS", "quiet")
        with pytest.raises(ValidationError):
            Settings(**OURS)


class TestTokenRefs:
    def test_organization_tenant_and_environment(self):
        assert tok_one(tok())["refs"] == [
            {"uid": f"orc:orc.example.com:org:{ORG}", "label": "Acme Corp"},
            {"uid": f"orc:orc.example.com:tenant:{TENANT}", "label": "OpsWay"},
            {"uid": f"orc:orc.example.com:odoo-env:{ENV}", "label": "Acme production"},
        ]

    def test_no_environment(self):
        e = tok_one(tok(env=False, tenant_id=None, tenant_uid=None, tenant=None))
        assert [r["uid"] for r in e["refs"]] == [f"orc:orc.example.com:org:{ORG}"]
        assert "for no environment" in e["title"]
        assert "Environment: none recorded for this token" in e["summary"]

    def test_the_summary_names_the_token_never_a_secret(self):
        s = tok_one(tok())["summary"]
        assert "ORC org token: acme-prod addon (rotated by Platform Support)" in s
        assert "Environment: Acme production — https://acme.odoo.com" in s
        assert "Last used: Fri 20 Nov 2026 08:59 UTC" in s
        assert "Last used: never" in tok_one(tok(last_used=None))["summary"]


class TestTokenPush:
    @respx.mock
    async def test_each_token_and_threshold_reaches_mind_once(self):
        route, seen = mind_that_remembers()
        hourly = [
            tok(days_left=6, observed_at="2026-11-20T09:25:00+00:00"),
            tok(days_left=6, observed_at="2026-11-20T10:25:00+00:00"),  # nothing new
            tok(days_left=5, observed_at="2026-11-21T09:25:00+00:00"),  # still the 7-day alert
            tok(days_left=1, observed_at="2026-11-25T09:25:00+00:00"),  # new: the 1-day alert
            tok(days_left=0, observed_at="2026-11-26T09:25:00+00:00"),  # still the 1-day alert
            tok(days_left=-1, expired=True, observed_at="2026-11-26T15:25:00+00:00"),  # new
            tok(days_left=-2, expired=True, observed_at="2026-11-27T15:25:00+00:00"),
        ]
        outcomes = [await handle("orc", push(r), S) for r in hourly]
        assert seen == {f"{TOKEN_ID}:in:7", f"{TOKEN_ID}:in:1", f"{TOKEN_ID}:expired"}
        assert [o for _, o in outcomes] == ["ingested", "refused", "refused", "ingested",
                                            "refused", "ingested", "refused"]
        assert route.call_count == len(hourly)

    @respx.mock
    async def test_nothing_due_calls_nobody(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        assert await handle("orc", push(tok(days_left=20)), S) == (204, "no event")
        assert await handle("orc", push({"kind": "org_token", "org_uid": "x"}), S) == (
            204, "not an ORC token record")
        assert route.call_count == 0

    @respx.mock
    async def test_a_token_record_is_never_read_as_a_trial(self):
        route, seen = mind_that_remembers()
        assert await handle("orc", push(tok(days_left=6)), S) == (204, "ingested")
        assert seen == {f"{TOKEN_ID}:in:7"}
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["type"] == orc.TOKEN_EXPIRING_TYPE

    @respx.mock
    async def test_a_superseded_token_reaches_mind_with_its_low_importance(self):
        route, seen = mind_that_remembers()
        assert await handle("orc", push(tok(newer_token=True)), S) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["importance"] == orc.SUPERSEDED_IMPORTANCE
        assert seen == {f"{TOKEN_ID}:in:7"}

    @respx.mock
    async def test_dropped_superseded_tokens_call_nobody(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        drop = S.model_copy(update={"orc_superseded_tokens": orc.SUPERSEDED_DROP})
        assert await handle("orc", push(tok(newer_token=True)), drop) == (204, "no event")
        assert route.call_count == 0


# --- ORC's own expiry register ----------------------------------------------------

PLATFORM = "osnova:opsway:platform:orc.example.com"
ITEM = "domain-example-com"
LAST_DAY = "2027-07-18"
ITEM_ID = f"orc:expiry:{ITEM}:expires:{LAST_DAY}"
# ORC's `warn_days` (the ORC API's default); this test's
# own copy, so a changed window on ORC's side is a fixture to update, not a silent pass.
WARN_DAYS = 30


def item(*, status="due", days_left=30, expires_on=LAST_DAY, today="2027-06-18", note=None,
         item_id=ITEM, **more) -> dict:
    """A record as readers/orc's `record.build_expiry_record` publishes it."""
    return {
        "schema_version": 1,
        "kind": "orc_expiry",
        "instance": "orc.example.com",
        "platform_uid": PLATFORM,
        "item_id": item_id,
        "item_kind": "domain",
        "name": "example.com",
        "where": "Example Registrar",
        "status": status,
        "expires_on": expires_on,
        "days_left": days_left,
        "note": note,
        "renewal": "Renewed at the registrar.",
        "verified_on": "2026-11-26",
        "renewed_by": "ORC Platform Support",
        "warn_days": WARN_DAYS,
        "today": today,
        "observed_at": f"{today}T09:25:00+00:00",
        **more,
    }


UNDATED = {"status": "unknown", "days_left": None, "expires_on": None,
           "note": "its mint date was not recorded", "item_id": "example-service-key"}


class TestExpiry:
    def test_a_due_item_is_raised_at_the_window_a_week_out_and_the_day_before(self):
        assert orc.expiry_threshold(item(days_left=WARN_DAYS)) == WARN_DAYS
        assert orc.expiry_threshold(item(days_left=8)) == WARN_DAYS
        assert orc.expiry_threshold(item(days_left=7)) == 7
        assert orc.expiry_threshold(item(days_left=2)) == 7
        assert orc.expiry_threshold(item(days_left=1)) == 1
        assert orc.expiry_threshold(item(days_left=0)) == 1

    def test_only_expired_due_and_unknown_items_are_news(self):
        for quiet in ({"status": "ok", "days_left": 400},
                      {"status": "auto", "days_left": None, "expires_on": None},
                      {"status": "never", "days_left": None, "expires_on": None}):
            assert orc.expiry_events(item(**quiet)) == []
        assert [e["type"] for e in orc.expiry_events(item())] == [orc.EXPIRY_DUE_TYPE]
        expired = item(status="expired", days_left=-1)
        assert [e["type"] for e in orc.expiry_events(expired)] == [orc.EXPIRY_EXPIRED_TYPE]
        assert [e["type"] for e in orc.expiry_events(item(**UNDATED))] == [orc.EXPIRY_UNKNOWN_TYPE]

    def test_orc_decides_due_not_the_connector(self):
        # 20 days left, but ORC did not call it due: nothing is said.
        assert orc.expiry_events(item(status="ok", days_left=20)) == []

    def test_ids_name_the_item_its_last_day_and_the_threshold(self):
        assert orc.expiry_events(item(days_left=25))[0]["id"] == f"{ITEM_ID}:in:{WARN_DAYS}"
        assert orc.expiry_events(item(days_left=5))[0]["id"] == f"{ITEM_ID}:in:7"
        expired = orc.expiry_events(item(status="expired", days_left=-3))[0]
        assert expired["id"] == f"{ITEM_ID}:expired" and expired["episode"] == expired["id"]
        renewed = orc.expiry_events(item(days_left=25, expires_on="2028-07-18"))[0]
        assert renewed["id"] == f"orc:expiry:{ITEM}:expires:2028-07-18:in:{WARN_DAYS}"

    def test_an_undated_item_is_reported_weekly_in_one_episode(self):
        monday = orc.expiry_events(item(**UNDATED, today="2026-11-23"))[0]
        sunday = orc.expiry_events(item(**UNDATED, today="2026-11-29"))[0]
        next_monday = orc.expiry_events(item(**UNDATED, today="2026-11-30"))[0]
        episode = "orc:expiry:example-service-key:unknown"
        assert monday["id"] == sunday["id"] == f"{episode}:2026-W48"
        assert next_monday["id"] == f"{episode}:2026-W49"
        assert monday["episode"] == next_monday["episode"] == episode

    def test_the_ref_is_orcs_platform_record_so_ps_orc_is_woken(self):
        event = orc.expiry_events(item())[0]
        assert event["refs"] == [{"uid": PLATFORM, "label": "ORC"}]
        assert event["source"] == "orc"

    def test_the_summary_says_what_it_is_when_and_how_to_renew(self):
        s = orc.expiry_events(item(days_left=30))[0]["summary"]
        assert "ORC domain: example.com" in s
        assert "Last valid day: Sun 18 Jul 2027 (UTC), 30 days left" in s
        assert "Renewal: Renewed at the registrar." in s
        assert "Renewed by: ORC Platform Support" in s
        assert "record the new date in ORC's expiry register" in s
        undated = orc.expiry_events(item(**UNDATED))[0]["summary"]
        assert "Note: its mint date was not recorded" in undated
        assert "Last valid day" not in undated


class TestExpiryPush:
    @respx.mock
    async def test_each_item_and_threshold_reaches_mind_once(self):
        route, seen = mind_that_remembers()
        hourly = [
            item(days_left=30, today="2027-06-18"),
            item(days_left=30, today="2027-06-18", observed_at="2027-06-18T10:25:00+00:00"),
            item(days_left=20, today="2027-06-28"),  # still the 30-day alert
            item(days_left=7, today="2027-07-11"),   # new: a week out
            item(days_left=1, today="2027-07-17"),   # new: the day before
            item(days_left=0, today="2027-07-18"),   # still the 1-day alert
            item(status="expired", days_left=-1, today="2027-07-19"),  # new
            item(status="expired", days_left=-2, today="2027-07-20"),
        ]
        outcomes = [await handle("orc", push(r), S) for r in hourly]
        assert seen == {f"{ITEM_ID}:in:{WARN_DAYS}", f"{ITEM_ID}:in:7", f"{ITEM_ID}:in:1",
                        f"{ITEM_ID}:expired"}
        assert [o for _, o in outcomes] == ["ingested", "refused", "refused", "ingested",
                                            "ingested", "refused", "ingested", "refused"]
        assert route.call_count == len(hourly)

    @respx.mock
    async def test_nothing_due_calls_nobody(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        assert await handle("orc", push(item(status="never", days_left=None, expires_on=None)),
                            S) == (204, "no event")
        assert await handle("orc", push({"kind": "orc_expiry", "item_id": ITEM}), S) == (
            204, "not an ORC expiry record")
        assert route.call_count == 0

    @respx.mock
    async def test_an_expiry_record_is_never_read_as_a_trial_or_a_token(self):
        route, seen = mind_that_remembers()
        assert await handle("orc", push(item()), S) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["type"] == orc.EXPIRY_DUE_TYPE and seen == {f"{ITEM_ID}:in:{WARN_DAYS}"}


# --- Task rooms that answered ------------------------------------------------------------

ROOM = "!AbCdEfGhIjKlMn:matrix.orc.example.com"
ROOM_UID = "orc:orc.example.com:task:AbCdEfGhIjKlMn_matrix.orc.example.com"
TURN = "5d1c0f3e-8a7b-4c6d-9e2f-1a3b5c7d9e0f"
BOB = orc.TASK_CLIENTS_DEFAULT
DOMAINS = ("example.com",)


def task(*, outcome="completed", trigger="message", key="NEX-42", env=True, org=True,
         creator="Anna@Example.com", directory_id="dir-anna", client=BOB, turn_id=TURN,
         **more) -> dict:
    """A record as readers/orc's `record.build_task_record` publishes it: keep it in step with
    readers/orc/tests/test_tasks.py's `test_a_record_is_the_row_with_this_lanes_uids`, which
    pins the whole record."""
    return {
        "schema_version": 1,
        "kind": "task_event",
        "instance": "orc.example.com",
        "event_id": 101,
        "created_at": "2026-12-04T10:15:30.000Z",
        "outcome": outcome,
        "turn_id": turn_id,
        "trigger": trigger,
        "room": {"id": ROOM, "uid": ROOM_UID, "jira_issue_key": key},
        "environment": ({
            "id": ENV, "uid": f"orc:orc.example.com:odoo-env:{ENV}", "name": "Nexorium/Staging",
            "org_id": ORG if org else None,
            "org_uid": f"orc:orc.example.com:org:{ORG}" if org else None,
            "organization": "Nexorium" if org else None,
        } if env else None),
        "creator": ({"email": creator, "directory_id": directory_id} if creator else None),
        "origin": ({"client_id": "client-1", "client_name": client} if client else None),
        "observed_at": "2026-12-04T10:16:02+00:00",
        **more,
    }


def task_one(r: dict) -> dict:
    events, why = orc.task_events(r, "opsway", "example", DOMAINS, (BOB,))
    assert len(events) == 1, why
    return events[0]


class TestTaskReplied:
    def test_the_rooms_creator_is_asked(self):
        e = task_one(task())
        assert e["id"] == f"orc:task:turn:{TURN}"
        assert (e["source"], e["type"]) == ("orc", "task.replied")
        assert e["t"] == "2026-12-04T10:15:30.000Z"
        # Mentioned, so the direct-ask rule wakes their agent; no `by`, the room's agent acted.
        assert e["people"] == [{"email": "anna@example.com", "part": "mentioned",
                                "uid": "email:opsway:anna@example.com"}]
        assert e["importance"] == orc.TASK_IMPORTANCE_DEFAULT
        assert "episode" not in e

    def test_the_refs_name_the_room_its_environment_organization_and_issue(self):
        refs = task_one(task())["refs"]
        assert [r["uid"] for r in refs] == [
            ROOM_UID,
            f"orc:orc.example.com:odoo-env:{ENV}",
            f"orc:orc.example.com:org:{ORG}",
            "jira:example:issue:NEX-42",
        ]
        assert refs[1]["label"] == "Nexorium/Staging" and refs[2]["label"] == "Nexorium"
        # A bare key would overwrite the issue's name in Mind.
        assert "label" not in refs[3]

    def test_only_what_there_is_is_referred_to(self):
        refs = task_one(task(key=None, env=False))["refs"]
        assert [r["uid"] for r in refs] == [ROOM_UID]
        refs = task_one(task(org=False))["refs"]
        assert len(refs) == 3 and all(":org:" not in r["uid"] for r in refs)

    def test_the_title_names_the_environment_and_issue(self):
        assert task_one(task())["title"] == "Nexorium/Staging, NEX-42: ORC's agent replied"
        assert task_one(task(key=None))["title"] == "Nexorium/Staging: ORC's agent replied"

    @pytest.mark.parametrize("outcome", ["max_turns", "error", "lost"])
    def test_the_title_says_an_outcome_other_than_completed(self, outcome):
        e = task_one(task(outcome=outcome))
        assert e["title"] == f"Nexorium/Staging, NEX-42: ORC's agent replied ({outcome})"
        assert "may be no reply" in e["summary"]

    def test_the_summary_says_how_to_read_the_room(self):
        s = task_one(task(trigger="wakeup"))["summary"]
        assert f"Read it with orc_read_messages on room {ROOM}" in s
        assert "Environment: Nexorium/Staging (ORC organization Nexorium)" in s
        assert "Jira issue: NEX-42" in s
        assert "started by a wake-up, ended completed" in s
        assert f"through {BOB}" in s and "directory id dir-anna" in s

    def test_a_wakeup_that_completed_asks_too(self):
        # An open question in the spec; sent for now, and the summary says which it was.
        assert task_one(task(trigger="wakeup"))["type"] == "task.replied"

    def test_no_environment_still_asks(self):
        e = task_one(task(env=False, key=None))
        assert e["title"].startswith("An ORC room without an environment: ")
        assert "Environment: none recorded" in e["summary"]

    def test_a_turn_orc_did_not_record_is_named_by_its_event(self):
        assert task_one(task(turn_id=None))["id"] == "orc:task:orc.example.com:event:101"

    @pytest.mark.parametrize(("record", "why"), [
        (task(creator=None), orc.TASK_NO_CREATOR),
        (task(creator="someone@client.example"), orc.TASK_OUTSIDE),
        # A look-alike domain is not ours.
        (task(creator="anna@example.com.evil.test"), orc.TASK_OUTSIDE),
        (task(client="Claude Code"), orc.TASK_OTHER_CLIENT),
        (task(client=None), orc.TASK_OTHER_CLIENT),
    ])
    def test_who_is_not_asked(self, record, why):
        assert orc.task_events(record, "opsway", "example", DOMAINS, (BOB,)) == ([], why)

    def test_the_rooms_orc_organization_plays_no_part(self):
        # Acceptance 6: an OpsWay engineer's room in a client's organization still asks.
        client_org = task()
        other = "77777777-6666-4555-8444-333333333333"
        client_org["environment"].update(org_id=other, organization="Client Ltd",
                                         org_uid=f"orc:orc.example.com:org:{other}")
        e = task_one(client_org)
        assert e["people"][0]["uid"] == "email:opsway:anna@example.com"
        assert f"orc:orc.example.com:org:{other}" in [r["uid"] for r in e["refs"]]

    def test_the_clients_are_a_setting(self):
        s = Settings(**OURS, orc_task_clients="Bob — personal business assistant, Other Bot")
        assert s.task_clients == (BOB, "Other Bot")
        assert Settings(**OURS).task_clients == (BOB,)
        with pytest.raises(ValidationError):
            Settings(**OURS, orc_task_importance=11)


class TestTaskPush:
    @respx.mock
    async def test_a_page_published_twice_asks_once(self):
        # Acceptance 7: the same page twice adds no second memory.
        route, seen = mind_that_remembers()
        assert await handle("orc", push(task()), S) == (204, "ingested")
        assert await handle("orc", push(task(observed_at="2026-12-04T10:17:02+00:00")), S) \
            == (204, "refused")
        assert seen == {f"orc:task:turn:{TURN}"} and route.call_count == 2

    @respx.mock
    async def test_what_asks_nobody_calls_nobody(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(202, json={"accepted": []}))
        assert await handle("orc", push(task(client="Claude Code")), S) == \
            (204, orc.TASK_OTHER_CLIENT)
        assert await handle("orc", push(task(creator=None)), S) == (204, orc.TASK_NO_CREATOR)
        assert await handle("orc", push({"kind": "task_event", "event_id": 1}), S) == \
            (204, "not an ORC task record")
        assert route.call_count == 0

    @respx.mock
    async def test_the_event_sent_is_the_one_made(self):
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(202, json={"accepted": [f"orc:task:turn:{TURN}"]}))
        await handle("orc", push(task()), S)
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["people"][0]["part"] == "mentioned" and sent["refs"][0]["uid"] == ROOM_UID
        assert sent["importance"] == S.orc_task_importance

    @respx.mock
    async def test_mind_down_is_a_retry(self):
        respx.post(OBSERVE).mock(return_value=httpx.Response(503))
        status, _ = await handle("orc", push(task()), S)
        assert status == 503

    @respx.mock
    async def test_the_push_uses_the_deployments_settings(self):
        ours = S.model_copy(update={"instance": "acme", "jira_site": "acme-jira",
                                    "org_domains": "acme.example",
                                    "orc_task_clients": "Acme Assistant",
                                    "orc_task_importance": 7})
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(202, json={"accepted": [f"orc:task:turn:{TURN}"]}))
        # OSNOVA's default client and domain are not this deployment's.
        assert await handle("orc", push(task()), ours) == (204, orc.TASK_OUTSIDE)
        assert await handle("orc", push(task(creator="bo@acme.example")), ours) == \
            (204, orc.TASK_OTHER_CLIENT)
        record = task(creator="bo@acme.example", client="Acme Assistant")
        assert await handle("orc", push(record), ours) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["people"][0]["uid"] == "email:acme:bo@acme.example"
        assert sent["refs"][-1] == {"uid": "jira:acme-jira:issue:NEX-42"}
        assert sent["importance"] == 7
