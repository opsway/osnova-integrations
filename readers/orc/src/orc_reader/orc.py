"""ORC's three admin reports, read-only: `GET /api/admin/ai-usage?days=7`,
`GET /api/admin/token-expiry?days=7` and `GET /api/admin/expiry-register`.

The report lists every live organization with its trial on OpsWay's AI key: the USD cap and what
OpsWay spent against it, the last day and the days left (computed by ORC's database), and flags
for what stands out. Platform admins only: it crosses every tenant.

**The credential is a platform admin's personal access token**, the same kind sync/orc used and
the widest ORC issues. Nothing narrower reads this report: a service token is
environment-scoped and data-plane only, an org token resolves to one organization, and the report
itself refuses anyone who is not `admin` on `platform:root`. What bounds it: this module issues
`GET` and nothing else, and the token is bound per secret, never at project level, so the other
lanes in `example-sync` cannot read it. Set an expiry when minting it: ORC's default is none.

**The contract this reader needs** is checked on every row (`contract_gaps`). An ORC without
trial terms has no `trial_end`, no `flags.trial_over`, and names the no-trial flag
`opsway_key_without_trial_cap`; against it the run fails and says so, rather than reading a
missing field as "no trial" and staying silent.

**The org-token expiry report** lists the org API tokens (an environment's addon
token) on live organizations and environments that expire, or expired, within the horizon. Same
gate, same token. An ORC without it answers 404, which is `OrcNotFound`, so the run can tell
"not released yet" from a refusal or a broken contract.

**The expiry register** lists ORC's own certificates, domains and service keys,
each with a `status` ORC computed against its `warn_days`. Same gate, same token. An ORC without
it answers 404 (`OrcNotFound`).
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any

import httpx
import structlog

log = structlog.get_logger("orc_reader.orc")

PATH = "/api/admin/ai-usage"
# The report's window. Only `flags.on_opsway_key` and the `*_in_window` counts depend on it: the
# trial's cap, spend and days do not. A week is ORC's default.
WINDOW_DAYS = 7
RETRIES = 4
BACKOFF = 2.0
# A refusal, not a hiccup: repeating it buries the cause.
_FATAL = (401, 403)
_RETRYABLE = (429,)

# Each row's fields this reader reads, by path. ORC's trial terms add `trial_end` and
# `flags.trial_over` and rename `opsway_key_without_trial_cap` to `opsway_key_without_trial`.
REQUIRED = (
    ("org_id",),
    ("organization",),
    ("trial_end", "ends_on"),
    ("trial_end", "days_left"),
    ("trial_end", "ended"),
    ("trial_cap", "cap_usd"),
    ("trial_cap", "used_usd"),
    ("trial_cap", "reached"),
    ("flags", "trial_over"),
    ("flags", "on_opsway_key"),
    ("flags", "opsway_key_without_trial"),
    # Whose turns keep working once a trial is over: absent, the summary would say "no key".
    ("credentials", "org_key"),
    ("credentials", "members_with_personal_key"),
    ("opsway_key", "last_used_at"),
    ("opsway_key", "requests_in_window"),
)


TOKEN_PATH = "/api/admin/token-expiry"
# How far ahead (and back, for expired tokens) the report looks. It must be one of ORC's
# `REPORT_HORIZON_DAYS` (7, 30, 90): any other value ORC answers with its default, 30. A week
# reaches the earliest alert (7 days before expiry) and keeps an expired token listed for a week,
# so a run that missed the moment still sees it.
TOKEN_HORIZON_DAYS = 7
_NOT_FOUND = 404

# Each token row's fields this reader reads (`ExpiringOrgToken`). `infrastructure` and `tenant`
# may be null as a whole (`TOKEN_NULLABLE`); when they are objects, their fields are required.
TOKEN_REQUIRED = (
    ("token_id",),
    ("name",),
    ("label",),
    ("expires_at",),
    ("days_left",),
    ("expired",),
    ("last_used",),
    ("newer_token",),
    ("infrastructure",),
    ("infrastructure", "id"),
    ("infrastructure", "name"),
    ("infrastructure", "url"),
    ("organization", "id"),
    ("organization", "name"),
    ("tenant",),
    ("tenant", "id"),
    ("tenant", "name"),
)
TOKEN_NULLABLE = ("infrastructure", "tenant")
# Never null in `ExpiringOrgToken` (the query lists only tokens with an expiry): a null here is a
# broken contract, not a token to skip.
TOKEN_NOT_NULL = ("token_id", "expires_at", "days_left", "expired", "newer_token")


EXPIRY_PATH = "/api/admin/expiry-register"

# The report's own fields this reader reads (`ExpiryReport`), and each item's (`ReportedItem`).
EXPIRY_REPORT_REQUIRED = ("renewed_by", "warn_days", "today", "needs_attention", "items")
EXPIRY_REQUIRED = (
    ("id",),
    ("kind",),
    ("name",),
    ("where",),
    ("status",),
    ("expires_on",),
    ("days_left",),
    ("note",),
    ("renewal",),
    ("verified_on",),
)
# Never null in `ReportedItem`; `expires_on`, `days_left` and `note` are null by status.
EXPIRY_NOT_NULL = ("id", "kind", "name", "status", "renewal", "verified_on")
# The statuses the ORC API defines. A status outside them is a
# changed contract, not one to read as "nothing to say".
EXPIRY_STATUSES = ("expired", "due", "unknown", "ok", "auto", "never")
# Statuses ORC gives only to an item with a date, so `expires_on` and `days_left` are set on them.
EXPIRY_DATED = ("expired", "due")


def _is_iso_day(value: Any) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


class OrcError(RuntimeError):
    """ORC refused, could not be reached, or answered outside the contract."""


class OrcNotFound(OrcError):
    """ORC has no such route: it predates the release that ships the report."""


def contract_gaps(rows: list[dict[str, Any]], required: tuple[tuple[str, ...], ...] = REQUIRED,
                  nullable: tuple[str, ...] = ()) -> list[str]:
    """The required fields missing from any row, as dotted paths (a field may be null, never
    absent). Below a top-level field named in `nullable`, a null object lacks nothing."""
    missing: set[str] = set()
    for row in rows:
        for path in required:
            node: Any = row
            for depth, key in enumerate(path):
                if node is None and depth == 1 and path[0] in nullable:
                    break
                if not isinstance(node, dict) or key not in node:
                    missing.add(".".join(path))
                    break
                node = node[key]
    return sorted(missing)


class Orc:
    """Read-only client over ORC's two admin reports."""

    def __init__(self, base_url: str, token: str, timeout: float = 60.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not token:
            raise OrcError("ORC_TOKEN is required: a platform admin's personal access token")
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers={"authorization": f"Bearer {token}", "accept": "application/json"},
            transport=transport,
        )

    def __enter__(self) -> Orc:
        return self

    def __exit__(self, *_: object) -> None:
        self._client.close()

    def ai_usage(self, days: int = WINDOW_DAYS) -> list[dict[str, Any]]:
        """Every live organization's row, checked against the contract."""
        body = self._get(PATH, days=str(days))
        rows = body.get("organizations")
        if not isinstance(rows, list):
            raise OrcError(f"{PATH}: no `organizations` list in the answer")
        gaps = contract_gaps(rows)
        if gaps:
            raise OrcError(
                f"{PATH}: rows lack {', '.join(gaps)}. ORC predates the trial's last day: "
                "nothing is published until it has it."
            )
        log.info("report", organizations=len(rows))
        return rows

    def token_expiry(self, days: int = TOKEN_HORIZON_DAYS) -> tuple[int, list[dict[str, Any]]]:
        """The report's horizon and every org token in it, checked against the contract.

        Raises `OrcNotFound` against an ORC without the token report.
        """
        body = self._get(TOKEN_PATH, days=str(days))
        rows = body.get("tokens")
        if not isinstance(rows, list):
            raise OrcError(f"{TOKEN_PATH}: no `tokens` list in the answer")
        gaps = contract_gaps(rows, TOKEN_REQUIRED, TOKEN_NULLABLE)
        gaps += sorted({f"{key} (null)" for row in rows for key in TOKEN_NOT_NULL
                        if key in row and row[key] is None})
        if gaps:
            raise OrcError(f"{TOKEN_PATH}: rows lack {', '.join(gaps)}: nothing is published.")
        horizon = body.get("horizon_days")
        log.info("token report", tokens=len(rows), horizon_days=horizon)
        return (horizon if isinstance(horizon, int) else days), rows

    def expiry_register(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The register's header (`renewed_by`, `warn_days`, `today`, `needs_attention`) and its
        items, checked against the contract.

        Raises `OrcNotFound` against an ORC without the expiry register.
        """
        body = self._get(EXPIRY_PATH)
        gaps = [key for key in EXPIRY_REPORT_REQUIRED if key not in body]
        rows = body.get("items")
        if not isinstance(rows, list):
            gaps.append("items (a list)")
            rows = []
        for key in ("warn_days", "needs_attention"):
            if not isinstance(body.get(key), int):
                gaps.append(f"{key} (an integer)")
        if not _is_iso_day(body.get("today")):
            gaps.append("today (a YYYY-MM-DD day)")
        gaps += contract_gaps(rows, EXPIRY_REQUIRED)
        gaps += sorted({f"{key} (null)" for row in rows for key in EXPIRY_NOT_NULL
                        if key in row and row[key] is None})
        statuses = [row.get("status") for row in rows]
        gaps += sorted({f"status {s!r}" for s in statuses
                        if s is not None and s not in EXPIRY_STATUSES})
        gaps += sorted({f"{key} (null on a {row['status']} item)" for row in rows
                        for key in ("expires_on", "days_left")
                        if row.get("status") in EXPIRY_DATED and row.get(key) is None})
        if gaps:
            raise OrcError(f"{EXPIRY_PATH}: {', '.join(sorted(set(gaps)))}: nothing is published.")
        header = {key: body[key] for key in EXPIRY_REPORT_REQUIRED if key != "items"}
        log.info("expiry register", items=len(rows), needs_attention=header["needs_attention"])
        return header, rows

    def _get(self, path: str, **params: str) -> dict[str, Any]:
        """One read, retried only where retrying can help: a 5xx, a 429, a dropped connection.

        ORC answers some refusals inside a 200 with `ok: false`, so the body is checked too.
        """
        for attempt in range(RETRIES):
            last = attempt == RETRIES - 1
            try:
                r = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                if last:
                    why = f"{path}: {type(exc).__name__} after {RETRIES} attempts"
                    raise OrcError(why) from exc
                time.sleep(BACKOFF * 2**attempt)
                continue
            if r.status_code in _FATAL:
                raise OrcError(
                    f"{path}: {r.status_code} from ORC. The report is for platform admins only: "
                    "ORC_TOKEN must be a personal access token of a platform admin, unexpired."
                )
            if r.status_code >= 500 or r.status_code in _RETRYABLE:
                if last:
                    raise OrcError(f"{path}: {r.status_code} after {RETRIES} attempts")
                log.warning("retrying", path=path, status=r.status_code, attempt=attempt + 1)
                time.sleep(BACKOFF * 2**attempt)
                continue
            if r.status_code == _NOT_FOUND:
                raise OrcNotFound(f"{path}: {_NOT_FOUND} from ORC: this ORC has no such route")
            if r.is_error:
                raise OrcError(f"{path}: {r.status_code} {r.text[:200]!r}")
            try:
                body = r.json()
            except ValueError as exc:
                raise OrcError(f"{path}: unparseable answer {r.text[:160]!r}") from exc
            if not isinstance(body, dict) or not body.get("ok"):
                raise OrcError(f"{path}: ORC answered ok=false: {str(body)[:200]!r}")
            return body
        raise OrcError(f"{path}: no answer")  # pragma: no cover - the loop returns or raises
