"""What `orc-ingested` carries: one organization's trial on OpsWay's AI key (`kind: "trial"`,
One org API token close to its expiry (`kind: "org_token"`), or one
item of ORC's own expiry register (`kind: "orc_expiry"`).

The reader is dumb: it publishes what ORC reports about each organization in
scope, on every run, and decides nothing. What is news, and the events' ids and episodes, are the
connector's (`connectors/osnova/.../orc.py`), and Mind keeps one of each id.

**In scope**: an organization with a trial (a cap or a last day), or one OpsWay's key served this
week with no trial limiting it (`flags.opsway_key_without_trial`). Every other organization is in
ORC's report and not here: this lane is about OpsWay's key.

**Nothing is recomputed.** `trial_end.days_left` is ORC's database's count, in Poland, and goes as
it came. `day` is the reader's own date in Poland when it read the report: the connector names a
lasting state's daily report by it, so it is a date in the same zone as ORC's trial days.

The record names no person and carries no secret: ORC's report has none (its property 4). Of the
credentials it carries only whether the organization has a key of its own and how many members
have a personal one, which is what says whose work stops once the trial is over.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 1
TRIAL_KIND = "trial"
TOKEN_KIND = "org_token"
EXPIRY_KIND = "orc_expiry"
# The zone ORC's trial days are in (`trial_end.ends_on` is "a day in Poland").
TRIAL_ZONE = ZoneInfo("Europe/Warsaw")


def in_scope(row: dict[str, Any]) -> bool:
    end, cap, flags = row.get("trial_end") or {}, row.get("trial_cap") or {}, row.get("flags") or {}
    return bool(end.get("ends_on") or cap.get("cap_usd") is not None
                or flags.get("opsway_key_without_trial"))


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def _int(value: Any) -> int | None:
    return None if value is None else int(value)


def build_record(row: dict[str, Any], instance: str, window_days: int,
                 observed_at: datetime) -> dict[str, Any]:
    """One row of ORC's report as the reader publishes it. Pure."""
    org_id = str(row["org_id"])
    tenant_id = str(row["tenant_id"]) if row.get("tenant_id") else None
    end, cap = row.get("trial_end") or {}, row.get("trial_cap") or {}
    flags, key = row.get("flags") or {}, row.get("opsway_key") or {}
    creds = row.get("credentials") or {}
    personal = creds.get("members_with_personal_key")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": TRIAL_KIND,
        "instance": instance,
        "org_id": org_id,
        # sync/orc's uids, so Mind meets one organization under one name.
        "org_uid": f"orc:{instance}:org:{org_id}",
        "organization": row.get("organization") or "",
        "tenant_id": tenant_id,
        "tenant_uid": f"orc:{instance}:tenant:{tenant_id}" if tenant_id else None,
        "tenant": row.get("tenant"),
        "trial_end": {
            "ends_on": end.get("ends_on"),
            "days_left": _int(end.get("days_left")),
            "ended": bool(end.get("ended")),
        },
        "trial_cap": {
            "cap_usd": _num(cap.get("cap_usd")),
            "used_usd": _num(cap.get("used_usd")) or 0.0,
            "remaining_usd": _num(cap.get("remaining_usd")),
            "reached": bool(cap.get("reached")),
        },
        "flags": {
            "trial_over": bool(flags.get("trial_over")),
            "trial_cap_reached": bool(flags.get("trial_cap_reached")),
            "trial_ended": bool(flags.get("trial_ended")),
            "on_opsway_key": bool(flags.get("on_opsway_key")),
            "opsway_key_without_trial": bool(flags.get("opsway_key_without_trial")),
        },
        "opsway_key": {
            "first_used_at": key.get("first_used_at"),
            "last_used_at": key.get("last_used_at"),
            "requests_in_window": int(key.get("requests_in_window") or 0),
            "failed_in_window": int(key.get("failed_in_window") or 0),
        },
        "own_keys": {
            "org_key": bool(creds.get("org_key")),
            # None when ORC could not say who the members are.
            "members_with_personal_key": (sum(int(n or 0) for n in personal.values())
                                          if isinstance(personal, dict) else None),
        },
        "window_days": window_days,
        "day": observed_at.astimezone(TRIAL_ZONE).date().isoformat(),
        "observed_at": observed_at.isoformat(),
    }


def build_token_record(row: dict[str, Any], instance: str, horizon_days: int,
                       observed_at: datetime) -> dict[str, Any]:
    """One row of ORC's org-token expiry report as the reader publishes it. Pure.

    Every row is published, on every run: which threshold a token has reached, and whether a
    newer token makes it low priority, are the connector's to decide. `days_left` and `expired`
    are ORC's database's, against its own `now()`, and go as they came. The record carries the
    token's id, name and label, never its secret (ORC's report has none).
    """
    org, env, tenant = row["organization"], row.get("infrastructure"), row.get("tenant")
    org_id = str(org["id"])
    tenant_id = str(tenant["id"]) if tenant else None
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": TOKEN_KIND,
        "instance": instance,
        "token_id": str(row["token_id"]),
        "token_name": row.get("name") or "",
        "token_label": row.get("label"),
        "expires_at": row["expires_at"],
        "days_left": int(row["days_left"]),
        "expired": bool(row["expired"]),
        "last_used": row.get("last_used"),
        "newer_token": bool(row["newer_token"]),
        # sync/orc's uid for an environment (`orc:<instance>:odoo-env:<infrastructures.id>`).
        "environment": ({
            "id": str(env["id"]),
            "uid": f"orc:{instance}:odoo-env:{env['id']}",
            "name": env.get("name"),
            "url": env.get("url") or "",
        } if env else None),
        "org_id": org_id,
        "org_uid": f"orc:{instance}:org:{org_id}",
        "organization": org.get("name") or "",
        "tenant_id": tenant_id,
        "tenant_uid": f"orc:{instance}:tenant:{tenant_id}" if tenant_id else None,
        "tenant": tenant.get("name") if tenant else None,
        "horizon_days": horizon_days,
        "observed_at": observed_at.isoformat(),
    }


def platform_uid(osnova_instance: str, instance: str) -> str:
    """The ORC platform's record in OSNOVA, which the agent that looks after ORC follows:
    `osnova:<OSNOVA instance>:platform:<host>`. The same uid ORC's uptime alerts are filed
    under."""
    return f"osnova:{osnova_instance}:platform:{instance}"


def build_expiry_record(row: dict[str, Any], header: dict[str, Any], instance: str,
                        osnova_instance: str, observed_at: datetime) -> dict[str, Any]:
    """One item of ORC's expiry register as the reader publishes it. Pure.

    Every item is published, on every run, whatever its status: what is news is the
    connector's. `status`, `days_left` and `today` are ORC's, against ORC's own day (UTC), and go
    as they came. The register holds no secret value and names no person.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": EXPIRY_KIND,
        "instance": instance,
        "platform_uid": platform_uid(osnova_instance, instance),
        "item_id": str(row["id"]),
        "item_kind": row["kind"],
        "name": row["name"],
        "where": row.get("where") or "",
        "status": row["status"],
        "expires_on": row.get("expires_on"),
        "days_left": _int(row.get("days_left")),
        "note": row.get("note"),
        "renewal": row["renewal"],
        "verified_on": row["verified_on"],
        "renewed_by": header["renewed_by"],
        "warn_days": int(header["warn_days"]),
        "today": header["today"],
        "observed_at": observed_at.isoformat(),
    }
