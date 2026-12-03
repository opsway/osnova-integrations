"""`python -m orc_reader`: one run, then exit (non-zero when it failed)."""

from __future__ import annotations

import logging
import sys

import structlog

from .config import Settings
from .orc import Orc, OrcError
from .publisher import MemorySink, Publisher, Sink
from .run import run


def main() -> int:
    s = Settings()
    logging.basicConfig(level=s.log_level.upper(), format="%(message)s", stream=sys.stdout)
    structlog.configure(
        processors=[structlog.processors.add_log_level, structlog.processors.JSONRenderer()],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(s.log_level.upper())),
    )
    log = structlog.get_logger("orc_reader")
    sink: Sink
    if s.dry_run:
        sink = MemorySink()
    else:
        if not s.topic_project_id:
            log.error("TOPIC_PROJECT_ID is empty and DRY_RUN is false: nowhere to publish")
            return 2
        sink = Publisher(s.topic_project_id, s.ingested_topic)
    try:
        with Orc(s.orc_base_url, s.orc_token) as orc:
            counts = run(orc, sink, s.orc_instance, s.osnova_instance)
    except OrcError as error:
        log.error("run failed", why=str(error))
        return 1
    log.info("run", dry_run=s.dry_run, instance=s.orc_instance, **counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
