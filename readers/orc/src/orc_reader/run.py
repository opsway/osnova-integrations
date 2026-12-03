"""One run: read ORC's three reports, publish a record per row in scope, exit.

Three lanes, one after the other, each on its own: the trials (ORC's AI usage report, repo
The org tokens close to expiry (ORC's token-expiry report), then ORC's own
certificates, domains and keys (its expiry register). An ORC without the register
is not a failure either, as with the token report. The trials are
published and flushed before the token report is read, and a failure in one lane does not stop
the other: the run fails afterwards, naming what failed. An ORC without the token report
is not a failure: the run says so and publishes the trials.

Stateless on purpose. Every run publishes every row in scope; the connector names each event by
the fact it reports (a trial's last day, a token's expiry and the threshold it reached), so a run
that finds nothing changed sends Mind ids it has already seen, and Mind ignores an id it has seen.
No Firestore, no memory to seed or to lose.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import structlog

from .orc import TOKEN_HORIZON_DAYS, WINDOW_DAYS, Orc, OrcError, OrcNotFound
from .publisher import Sink
from .record import build_expiry_record, build_record, build_token_record, in_scope

log = structlog.get_logger("orc_reader.run")

# `token_report` in the run's counts: what became of ORC's token-expiry report.
TOKEN_REPORT_READ = "read"
TOKEN_REPORT_ABSENT = "absent"  # 404: an ORC without the token report
# `expiry_report` in the run's counts: what became of ORC's expiry register.
EXPIRY_REPORT_READ = "read"
EXPIRY_REPORT_ABSENT = "absent"  # 404: an ORC without the expiry register


def run(orc: Orc, sink: Sink, instance: str, osnova_instance: str,
        now: datetime | None = None) -> dict[str, Any]:
    """Every lane's counts. Raises if any lane failed (after the others ran), or the topic did."""
    now = now or datetime.now(UTC)
    counts: dict[str, Any] = {}
    failures: list[str] = []
    # Any exception, not only ORC's: a lane that breaks in an unforeseen way (a bad row, the
    # topic) must not take the other lane down with it. The run still fails afterwards.
    try:
        counts.update(trials(orc, sink, instance, now))
    except Exception as error:  # noqa: BLE001 - reported below, the run fails
        failures.append(_failed("trials", error))
    try:
        counts.update(tokens(orc, sink, instance, now))
    except OrcNotFound as error:
        # Not released yet: the route is ORC's to ship. Quiet, but in every run's log.
        log.warning("token report absent", why=str(error),
                    hint="this ORC has no token report: no token alerts until it does")
        counts["token_report"] = TOKEN_REPORT_ABSENT
    except Exception as error:  # noqa: BLE001 - reported below, the run fails
        failures.append(_failed("tokens", error))
    try:
        counts.update(expiry(orc, sink, instance, osnova_instance, now))
    except OrcNotFound as error:
        log.warning("expiry register absent", why=str(error),
                    hint="this ORC has no expiry register: no expiry alerts until it does")
        counts["expiry_report"] = EXPIRY_REPORT_ABSENT
    except Exception as error:  # noqa: BLE001 - reported below, the run fails
        failures.append(_failed("expiry", error))
    if failures:
        # What the lane that worked published is still worth a line: main() logs no counts on
        # a failed run.
        log.info("run partial", **counts)
        raise OrcError(" | ".join(failures))
    return counts


def _failed(lane: str, error: Exception) -> str:
    """Log a lane's failure (with its traceback unless it is ORC's own) and say what failed."""
    if isinstance(error, OrcError):
        log.error("lane failed", lane=lane, why=str(error))
        return str(error)
    log.error("lane failed", lane=lane, why=f"{type(error).__name__}: {error}", exc_info=error)
    return f"{lane}: {type(error).__name__}: {error}"


def trials(orc: Orc, sink: Sink, instance: str, now: datetime) -> dict[str, int]:
    """Organizations listed, in scope, over, without a trial, published."""
    rows = orc.ai_usage(WINDOW_DAYS)
    counts = {"listed": len(rows), "in_scope": 0, "over": 0, "without_trial": 0, "published": 0}
    for row in rows:
        if not in_scope(row):
            continue
        record = build_record(row, instance, WINDOW_DAYS, now)
        counts["in_scope"] += 1
        counts["over"] += record["flags"]["trial_over"]
        counts["without_trial"] += record["flags"]["opsway_key_without_trial"]
        # Outcomes only: ids and ORC's own counts, never a name.
        log.info("organization", org_id=record["org_id"],
                 days_left=record["trial_end"]["days_left"],
                 over=record["flags"]["trial_over"],
                 without_trial=record["flags"]["opsway_key_without_trial"])
        sink.publish_record(record)
        counts["published"] += 1
    sink.flush()
    return counts


def tokens(orc: Orc, sink: Sink, instance: str, now: datetime) -> dict[str, Any]:
    """Org tokens listed, expired, with a newer token, published; and the report's state."""
    horizon, rows = orc.token_expiry(TOKEN_HORIZON_DAYS)
    counts: dict[str, Any] = {"token_report": TOKEN_REPORT_READ, "tokens_listed": len(rows),
                              "tokens_expired": 0, "tokens_superseded": 0,
                              "tokens_published": 0}
    for row in rows:
        record = build_token_record(row, instance, horizon, now)
        counts["tokens_expired"] += record["expired"]
        counts["tokens_superseded"] += record["newer_token"]
        # Outcomes only: ids and ORC's own counts, never a name.
        log.info("org token", token_id=record["token_id"], org_id=record["org_id"],
                 days_left=record["days_left"], expired=record["expired"],
                 newer_token=record["newer_token"])
        sink.publish_record(record)
        counts["tokens_published"] += 1
    sink.flush()
    return counts


def expiry(orc: Orc, sink: Sink, instance: str, osnova_instance: str,
           now: datetime) -> dict[str, Any]:
    """Register items listed, needing attention (ORC's count), published; and the report's state."""
    header, rows = orc.expiry_register()
    counts: dict[str, Any] = {"expiry_report": EXPIRY_REPORT_READ, "expiry_listed": len(rows),
                              "expiry_needs_attention": int(header["needs_attention"]),
                              "expiry_published": 0}
    for row in rows:
        record = build_expiry_record(row, header, instance, osnova_instance, now)
        log.info("expiry item", item_id=record["item_id"], status=record["status"],
                 days_left=record["days_left"])
        sink.publish_record(record)
        counts["expiry_published"] += 1
    sink.flush()
    return counts
