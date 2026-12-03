"""Print the participant rows Grain actually returns, and write nothing.

This exists because a question about identity kept being answered by inference
instead of by data: *is a participant's id the same for the same person in two
different recordings?* The mirror cannot answer it — for an addressed
participant the account is keyed on the address and the id is discarded — and
Grain's MCP does not return participant ids at all, so the only place the answer
lives is the public API's raw response.

Guessing at it cost real credibility once already. So this is an instrument
rather than a one-off script: given recording ids, it fetches each one and prints
every participant row verbatim — id, name, email, scope, observed — and a summary
of which ids recur across the recordings asked for.

It holds no write path. `DIAGNOSE_RECORDINGS` is read, the graph is never
touched, the topic is never touched, and it refuses to run without explicit ids
so it can never become a sweep by accident.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .config import Settings
from .grain import GrainClient


def _rows(node: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for p in node.get("participants") or []:
        if isinstance(p, dict):
            out.append(p)
    return out


async def run(settings: Settings, recording_ids: list[str]) -> int:
    """Fetch each recording and print its participant rows. Returns an exit code."""
    if not recording_ids:
        print("DIAGNOSE_RECORDINGS is empty — name the recordings to inspect")
        return 2

    settings.require_credentials()
    seen: dict[str, list[tuple[str, str]]] = defaultdict(list)
    read: list[str] = []

    async with GrainClient(settings.grain_token,
                           base_url=settings.grain_base_url,
                           api_version=settings.grain_api_version) as grain:
        for rid in recording_ids:
            node = await grain.recording(rid)
            if node is None:
                print(f"\n=== {rid}\n  not visible to this token")
                continue
            read.append(rid)
            title = (node.get("title") or "")[:60]
            print(f"\n=== {rid}  {title!r}")
            print(f"  {'participant id':<38} {'confirmed':<10} {'scope':<9} "
                  f"{'email':<32} name")
            for p in _rows(node):
                pid = str(p.get("id") or "—")
                email = str(p.get("email") or "—")
                print(f"  {pid:<38} {str(p.get('confirmed_attendee', '')):<10} "
                      f"{str(p.get('scope') or '—'):<9} {email:<32} {p.get('name')}")
                if p.get("id"):
                    seen[str(p["id"])].append((rid, str(p.get("name") or "")))

    # A conclusion needs data. Read nothing and this said "no id appeared in more
    # than one recording", which is a finding it had not earned — the same shape
    # of error as reporting a clean diff after a failed listing.
    if not read:
        print(f"\nread 0 of {len(recording_ids)} recordings — no conclusion available. "
              "Check the ids and that this token can see them.")
        return 1

    # The whole point: an id that appears in more than one recording is a
    # workspace-level identifier, and one that never does is per-recording.
    shared = {k: v for k, v in seen.items() if len({r for r, _ in v}) > 1}
    print(f"\n{len(seen)} distinct participant ids across {len(read)} recordings read")
    if shared:
        print("ids that appear in MORE THAN ONE recording — these are stable keys:")
        for pid, appearances in sorted(shared.items()):
            names = sorted({n for _, n in appearances})
            print(f"  {pid}  ×{len(appearances)}  {names}")
    elif len(read) < 2:
        print("only one recording was read — stability across recordings is "
              "unanswerable from a single one")
    else:
        print("no participant id appeared in more than one recording — "
              "every id is scoped to its own recording")
    return 0
