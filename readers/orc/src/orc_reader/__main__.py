"""`python -m orc_reader`: one run of `orc-reader` (ORC's admin reports), then exit (non-zero
when it failed). `python -m orc_reader tasks`: one run of `orc-task-reader` (ORC's task events
feed). One image, two Cloud Run jobs; the task job is deployed with `--args=tasks`."""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from .config import Settings
from .cursor import Cursor, CursorConflict, GcsCursor, MemoryCursor
from .orc import Orc, OrcError
from .publisher import MemorySink, Publisher, Sink
from .run import run
from .tasks import run_tasks

JOBS = ("reports", "tasks")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    job = args[0] if args else "reports"
    s = Settings()
    logging.basicConfig(level=s.log_level.upper(), format="%(message)s", stream=sys.stdout)
    structlog.configure(
        processors=[structlog.processors.add_log_level, structlog.processors.JSONRenderer()],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(s.log_level.upper())),
    )
    log = structlog.get_logger("orc_reader")
    if job not in JOBS or len(args) > 1:
        log.error("unknown arguments", args=args, jobs=JOBS)
        return 2
    sink: Sink
    if s.dry_run:
        sink = MemorySink()
    else:
        if not s.topic_project_id:
            log.error("TOPIC_PROJECT_ID is empty and DRY_RUN is false: nowhere to publish")
            return 2
        sink = Publisher(s.topic_project_id, s.ingested_topic)
    if job == "tasks":
        return _tasks(s, sink, log)
    try:
        with Orc(s.orc_base_url, s.orc_token) as orc:
            counts = run(orc, sink, s.orc_instance, s.osnova_instance)
    except OrcError as error:
        log.error("run failed", why=str(error))
        return 1
    log.info("run", dry_run=s.dry_run, instance=s.orc_instance, **counts)
    return 0


def _tasks(s: Settings, sink: Sink, log: Any) -> int:
    cursor: Cursor
    if s.task_state_bucket:
        # A dry run keeps a cursor of its own, never the live one (Settings.task_dry_run_object).
        name = s.task_dry_run_object if s.dry_run else s.task_state_object
        cursor = GcsCursor(s.task_state_bucket, name)
    elif s.dry_run:
        log.warning("TASK_STATE_BUCKET is empty: the cursor is in memory, so this run starts "
                    "at head and reads nothing")
        cursor = MemoryCursor()
    else:
        log.error("TASK_STATE_BUCKET is empty and DRY_RUN is false: nowhere to keep the cursor")
        return 2
    try:
        with Orc(s.orc_base_url, s.orc_token) as orc:
            counts = run_tasks(orc, sink, cursor, s.orc_instance, s.task_pages, s.task_limit)
    except (OrcError, CursorConflict) as error:
        log.error("task run failed", why=str(error))
        return 1
    log.info("task run", dry_run=s.dry_run, instance=s.orc_instance, **counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
