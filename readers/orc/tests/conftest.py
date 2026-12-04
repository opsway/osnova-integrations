from __future__ import annotations

import copy
from typing import Any

import pytest

BASE = "https://orc.test"
ORG = "0b9a1c2e-5d4f-4e3a-9b8c-7d6e5f4a3b21"
TENANT = "6f1e2d3c-4b5a-4968-8776-655443322110"

# One organization as `GET /api/admin/ai-usage` returns it (the ORC API).
ROW: dict[str, Any] = {
    "org_id": ORG,
    "organization": "Acme Corp",
    "tenant_id": TENANT,
    "tenant": "OpsWay",
    "window": {"totals": {"requests": 120, "failed": 0, "input": 1, "output": 1,
                          "cache_read": 0, "cache_creation": 0}, "by_key": []},
    "to_date": {"totals": {"requests": 900, "failed": 3, "input": 1, "output": 1,
                           "cache_read": 0, "cache_creation": 0}, "by_tier": []},
    "opsway_key": {"first_used_at": "2026-11-04T08:00:00.000Z",
                   "last_used_at": "2026-11-18T09:12:44.000Z",
                   "requests_in_window": 120, "failed_in_window": 0},
    "credentials": {"org_key": None,
                    "members_with_personal_key": {"oauth": 1, "api_key": 1},
                    "members": 6},
    "trial_cap": {"cap_usd": 50, "used_usd": 10.5, "remaining_usd": 39.5, "reached": False},
    "trial_end": {"ends_on": "2026-11-25", "days_left": 7, "ended": False},
    "flags": {"trial_cap_reached": False, "trial_ended": False, "trial_over": False,
              "on_opsway_key": True, "opsway_key_without_trial": False},
}


def row(**over: Any) -> dict[str, Any]:
    """`ROW`, with top-level keys or `section.key` paths replaced."""
    out = copy.deepcopy(ROW)
    for key, value in over.items():
        if "__" in key:
            section, field = key.split("__", 1)
            out[section][field] = value
        else:
            out[key] = value
    return out


def report(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "window": {"days": 7, "since": "2026-11-11T09:25:00.000Z"},
            "metered_since": "2026-10-01T00:00:00.000Z", "organizations": list(rows)}


TOKEN = "fake-token-0001"
ENV = "9e8d7c6b-5a49-4382-a716-152433425160"

# One org API token as `GET /api/admin/token-expiry` returns it (the ORC API; the report's
# fields beside `ok`). Every field, none added.
TOKEN_ROW: dict[str, Any] = {
    "token_id": TOKEN,
    "name": "acme-prod addon",
    "label": "rotated by Platform Support",
    "expires_at": "2026-11-26T14:00:00.000Z",
    "days_left": 6,
    "expired": False,
    "last_used": "2026-11-20T08:59:12.000Z",
    "newer_token": False,
    "infrastructure": {"id": ENV, "name": "Acme production", "url": "https://acme.odoo.com"},
    "organization": {"id": ORG, "name": "Acme Corp"},
    "tenant": {"id": TENANT, "name": "OpsWay"},
}


def token_row(**over: Any) -> dict[str, Any]:
    """`TOKEN_ROW`, with top-level keys or `section.key` paths replaced."""
    out = copy.deepcopy(TOKEN_ROW)
    for key, value in over.items():
        if "__" in key:
            section, field = key.split("__", 1)
            out[section][field] = value
        else:
            out[key] = value
    return out


def token_report(*rows: dict[str, Any], horizon_days: int = 7) -> dict[str, Any]:
    return {"ok": True, "horizon_days": horizon_days, "tokens": list(rows)}


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("orc_reader.orc.time.sleep", lambda _s: None)


# ORC's expiry register as `GET /api/admin/expiry-register` returns it (the ORC API; the
# report's fields beside `ok`). Every field, none added.
EXPIRY_ITEM: dict[str, Any] = {
    "id": "domain-example-com",
    "kind": "domain",
    "name": "example.com",
    "where": "Example Registrar",
    "status": "due",
    "expires_on": "2027-07-18",
    "days_left": 30,
    "note": None,
    "renewal": "Renewed at the registrar.",
    "verified_on": "2026-11-26",
}
UNDATED_ITEM: dict[str, Any] = {
    "id": "example-service-key",
    "kind": "token",
    "name": "API key for an example service",
    "where": "the service's configuration",
    "status": "unknown",
    "expires_on": None,
    "days_left": None,
    "note": "A key lasts a year from when it is minted.",
    "renewal": "Mint a new key.",
    "verified_on": "2026-11-19",
}


def expiry_item(base: dict[str, Any] = EXPIRY_ITEM, **over: Any) -> dict[str, Any]:
    out = copy.deepcopy(base)
    out.update(over)
    return out


def expiry_report(*items: dict[str, Any], needs_attention: int | None = None) -> dict[str, Any]:
    attention = sum(i.get("status") in ("expired", "due", "unknown") for i in items)
    return {"ok": True, "renewed_by": "ORC Platform Support", "warn_days": 30,
            "today": "2027-06-18",
            "needs_attention": attention if needs_attention is None else needs_attention,
            "items": list(items)}


# One row of ORC's task events feed as `GET /api/admin/task-events` returns it (ADR-126; the
# route's `TaskEventRow`). Every field, none added.
ROOM = "!AbCdEfGhIjKlMn:matrix.orc.example.com"
TURN = "5d1c0f3e-8a7b-4c6d-9e2f-1a3b5c7d9e0f"
TASK_EVENT: dict[str, Any] = {
    "id": 101,
    "created_at": "2026-12-04T10:15:30.000Z",
    "outcome": "completed",
    "turn_id": TURN,
    "trigger": "message",
    "room": {"id": ROOM, "jira_issue_key": "NEX-42"},
    "environment": {"id": ENV, "name": "Nexorium/Staging", "organization_id": ORG,
                    "organization": "Nexorium"},
    "creator": {"email": "anna@example.com", "directory_id": "dir-anna"},
    "origin": {"client_id": "client-bob", "client_name": "Bob — personal business assistant"},
}


def task_event(id: int = 101, **over: Any) -> dict[str, Any]:
    """`TASK_EVENT` with another id, and top-level keys or `section.key` paths replaced."""
    out = copy.deepcopy(TASK_EVENT)
    out["id"] = id
    out["turn_id"] = f"5d1c0f3e-8a7b-4c6d-9e2f-{id:012d}"
    for key, value in over.items():
        if "__" in key:
            section, field = key.split("__", 1)
            out[section][field] = value
        else:
            out[key] = value
    return out


def task_page(*events: dict[str, Any], next_after: int, head: int) -> dict[str, Any]:
    return {"ok": True, "events": list(events), "next_after": next_after, "head": head}
