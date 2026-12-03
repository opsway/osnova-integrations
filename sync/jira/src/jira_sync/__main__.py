"""`python -m jira_sync` — one reconciliation.

Reads Jira, diffs it against what was last published, and publishes the
difference on `jira-changed`, which osnova-connector pushes into OSNOVA's Mind.
Nothing else: since Mycelium's retirement this sync writes no
graph and calls no MCP.

DRY_RUN=true (the default) does everything up to and including the diff, then
reports what it would publish and touches neither the topic nor the state. A
misconfigured run is inert rather than destructive.
"""

from __future__ import annotations

import asyncio
import logging

import structlog

from .config import get_settings
from .ingest import run
from .state import GcsState, MemoryState


async def main() -> int:
    s = get_settings()
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, s.log_level.upper(), logging.INFO)
        )
    )

    publish = None
    if not s.dry_run:
        if not s.topic_project_id:
            print("DRY_RUN=false but TOPIC_PROJECT_ID is empty — refusing to run")
            return 2
        if not s.state_bucket:
            # Without its state every run would announce the whole lane.
            print("DRY_RUN=false but STATE_BUCKET is empty — refusing to run")
            return 2
        from .publisher import Publisher

        publisher = Publisher(s.topic_project_id, s.changed_topic)
        publish = publisher.publish
    else:
        print("DRY_RUN — diffing only, publishing and remembering nothing\n")

    # A dry run reads the real state when it can, so it reports what a real run
    # would publish; it never writes it (`run` saves only after a publish).
    state = GcsState(s.state_bucket, s.state_object) if s.state_bucket else MemoryState()
    counts = await run(s, state, publish=publish)

    print("\nrecords:")
    for kind, n in counts.items():
        print(f"  {kind:<14} {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
