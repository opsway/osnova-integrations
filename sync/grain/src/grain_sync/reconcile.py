"""What changed in Grain, worked out without remembering anything.

Same principle as the other three syncs — ask the source what it has, ask the
graph what it holds, send the difference — with one part that has to be built
rather than read off the record.

**A recording states no version.** Jira hands back `updated`, Odoo `write_date`,
a Git repository a digest of its ref heads. Grain's recording object carries
`start_datetime`, `end_datetime` and `duration_ms`, and nothing that says when
the *record* last changed — while the things this sync stores demonstrably do
change after the recording ends: a title gets fixed, a tag gets added, a
participant who joined as a phone number gets resolved to an address hours later.

So the version is a **digest of exactly the fields this sync stores**.
That is not a workaround, it is the honest definition: the question a diff asks is "is
what I hold still what the source says", and for a record with no clock that is
the only way to ask it. `sync/jira` reached the same answer for a project, whose
API has no timestamp either.

Two properties the digest must have, and both are easy to lose:

* **It covers what is stored, and nothing else.** Hashing the whole response
  would fold in `thumbnail_url`, which carries an expiring signature, and every
  recording would be "changed" on every run — a full sync wearing an incremental
  costume, visible only as cost.
* **It is order-stable.** Participants arrive in whatever order Grain assembled
  them, and tags likewise. Unsorted, a re-ordered list is an edit. So every list
  in the material is sorted first.

**Deletion is bounded by what was actually read.** A recording absent from a full
listing is gone; a recording absent from a *windowed* listing is merely outside
the window. The caller passes `windowed=True` when `SINCE` is set and nothing is
tombstoned — the same rule that stops one Jira tenant's run retiring another
tenant's issues.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger("grain_sync.reconcile")

# `grain:{workspace}:meeting:{id}` — the shape this sync mints for a recording.
# Anything else in the lane was not read from a recording, so the source cannot
# be missing it and it must never be diffed as a deletion. The workspace is
# captured rather than skipped over, for the reason `sync/jira` captures the
# site: `mirror_digest` answers for the whole lane, so a second workspace's
# meetings would otherwise be tombstoned by the first workspace's run.
_MEETING_UID = re.compile(r"^grain:(?P<workspace>[^:]+):meeting:(?P<id>[A-Za-z0-9._-]+)$")


def version_of(material: dict[str, Any]) -> str:
    """A stable digest of the fields this sync stores for one recording.

    `material` is built by the caller from the *normalised* record rather than
    from the API response, so the digest changes when the mapping changes — which
    is correct and is what makes a mapping fix propagate without a `FULL` run.

    Lists are sorted and everything is JSON with sorted keys, so the only thing
    that can move the digest is a value this sync would write differently.
    """
    canonical = {
        k: sorted(v) if isinstance(v, (list, tuple, set)) else v
        for k, v in material.items()
    }
    blob = json.dumps(canonical, sort_keys=True, default=str)
    # Sixteen hex characters, like `sync/jira`'s project digest. A collision needs
    # ~2^32 recordings to become likely, against a corpus of hundreds.
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


@dataclass
class Diff:
    """What one run owes."""

    stale: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    unchanged: int = 0
    # Meetings in the lane belonging to a workspace this run did not read.
    # Counted so a misconfiguration is visible rather than destructive.
    foreign: int = 0
    # uid -> label, for the gone ones. A deletion leaves only a uid, and the
    # graph is the only thing that still knows what it was written as.
    labels: dict[str, str] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.stale and not self.gone


def compare(
    source: dict[str, str],
    digest: list[dict[str, Any]],
    *,
    workspaces: set[str] | None = None,
    windowed: bool = False,
) -> Diff:
    """Diff two projections of the recording set.

    `source` maps meeting uid -> field digest, for every recording this run read.
    `digest` is `[{uid, version, label}]` for the lane, filtered to `:Meeting`.

    `windowed` says the listing was bounded by `SINCE`, in which case **nothing
    is reported gone**. A window makes absence meaningless: the recordings before
    it were not asked about, so nothing was learned about them. Reporting them as
    deletions would retire the back catalogue on the first bounded run, quietly
    and idempotently.
    """
    diff = Diff()
    held = {r["uid"]: r.get("version") for r in digest}
    diff.labels = {r["uid"]: r.get("label", "Meeting") for r in digest}

    for uid, ver in source.items():
        if held.get(uid) != ver:
            diff.stale.append(uid)
        else:
            diff.unchanged += 1

    already_gone = {r["uid"] for r in digest if r.get("deleted")}
    for uid in held:
        if uid in source:
            continue
        m = _MEETING_UID.match(uid)
        if not m:
            # An Account uid, or something synthesised. Only recordings are
            # projected here, so only recordings can be missing from the
            # projection. An account is never tombstoned by this sync at all: a
            # participant who stops appearing in new meetings has not stopped
            # existing, and the meetings they did attend still point at them.
            continue
        if workspaces is not None and m.group("workspace") not in workspaces:
            diff.foreign += 1
            continue
        if uid in already_gone:
            # Tombstoned on an earlier run. It stays in the graph and stays
            # absent from the source, so without this it is "newly gone" every
            # run — the write idempotent, the announcement not.
            continue
        if windowed:
            continue
        diff.gone.append(uid)

    diff.stale.sort()
    diff.gone.sort()
    log.info("diff", stale=len(diff.stale), gone=len(diff.gone),
             unchanged=diff.unchanged, foreign=diff.foreign, windowed=windowed)
    return diff
