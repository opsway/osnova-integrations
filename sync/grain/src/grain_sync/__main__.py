"""`python -m grain_sync` — one run of the `grain-ingested` stream.

Lists every recording the workspace token can see (a week on ordinary runs,
everything on the nightly sweep) and publishes what changed about each one on
`grain-ingested`, which osnova-connector pushes into OSNOVA's Mind. Since
Mycelium's retirement that is all it does: no graph, no
`grain-changed`, no transcript, no Fleet doorbell.

DRY_RUN=true (the default) lists and plans against the stream's state, then
reports what it would publish and touches neither the topic nor the state.
"""

from __future__ import annotations

import asyncio
import logging

import structlog

from .config import get_settings
from .ingest import run


async def main() -> int:
    s = get_settings()
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, s.log_level.upper(), logging.INFO)
        )
    )

    if s.probe:
        from .probe import run as probe

        sample = "" if s.probe.strip().lower() in ("1", "true", "yes") else s.probe.strip()
        print("PROBE — asking the API what it supports; nothing will be written\n")
        return await probe(s, sample)

    # Diagnosis short-circuits everything, and does so *before* the graph client
    # exists: it asks Grain a question about its own data and has no business
    # holding a graph connection while it does.
    if s.diagnose_ids:
        from .diagnose import run as diagnose

        print(f"DIAGNOSE — inspecting {len(s.diagnose_ids)} recording(s); "
              "nothing will be written or published\n")
        return await diagnose(s, s.diagnose_ids)

    from .stream import FirestoreState, Stream

    publish = flush = None
    if not s.dry_run:
        if not s.topic_project_id or not s.ingested_topic:
            print("DRY_RUN=false but TOPIC_PROJECT_ID or INGESTED_TOPIC is empty — refusing to run")
            return 2
        from .publisher import Publisher

        ingested = Publisher(s.topic_project_id, s.ingested_topic)
        publish, flush = ingested.publish_record, ingested.flush
    else:
        print("DRY_RUN — listing and planning only, publishing and remembering nothing\n")

    # A dry run reads the real state, so it reports what a real run would publish.
    stream = Stream(FirestoreState(s.stream_project_id, s.stream_database), publish, flush)
    counts = await run(s, stream, dry_run=s.dry_run)

    print("\nthis run:")
    for kind, n in sorted(counts.items()):
        print(f"  {kind:<26} {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
