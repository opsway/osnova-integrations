"""What changed in Jira: the source's projection against what was last published.

There is no cursor here, and that is the design rather than an omission. A
watermark records *where we got to* and rots in two ways: it advances past
records that were sent but never landed, and it is measured on a clock that is
not the source's.

So instead: ask the source what it has, read the digest of what was last
published (`state`; until Mycelium was retired this was the
graph's `mirror_digest`, in the same shape), and send the difference. Both
projections carry **the source's own version** of each record, so there is no
clock to skew and no overlap window to guess at.

    source   {uid: updated}        one JQL search asking for one field
    state    {uid: version}        one object, read once per run

    in source, not in state   →  new
    versions differ           →  changed
    in state, not in source   →  gone
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog

log = structlog.get_logger("jira_sync.reconcile")

# `jira:{site}:{kind}:{KEY}` — the shape the sync mints. Anything else in the
# lane was not read from a Jira record, so the source cannot be missing it and it
# must never be diffed as a deletion. Issue keys are `ABC-123`; project keys are
# the bare `ABC`, so the key pattern has to admit both.
#
# The site is **captured**, not skipped over, and that is what makes reading more
# than one tenant safe. `mirror_digest` answers for the whole `jira` lane, so a
# run that read only `example` receives `acme`'s records too — and every one of
# them is "in the graph, not in the source". Without the site bound to the sites
# actually read, every issue of the second tenant is tombstoned by the first
# tenant's run, quietly and idempotently.
_SOURCE_UID = re.compile(
    r"^jira:(?P<site>[^:]+):(?P<kind>issue|project):(?P<key>[A-Z][A-Z0-9_]*(?:-\d+)?)$")


def version(value: Any) -> str | None:
    """One canonical spelling of a record's version, from either side.

    Jira hands back `2026-08-16T14:37:57.123+0000` — millisecond precision and
    an offset with no colon, which `fromisoformat` rejected before 3.11 and
    still will not match the graph's `2026-08-16T14:37:57+00:00` as a string.
    They are the same instant, and comparing the spellings would mark every
    issue changed on every run: a full sync wearing an incremental costume,
    visible only as cost.

    Truncated to the second, and normalised to UTC without a suffix, so that
    both sides of the diff are written the same way. The milliseconds are
    dropped deliberately — Jira reports them, the graph round-trips them
    inconsistently, and an edit that never happened is worse than a second of
    resolution nobody queries.
    """
    if value in (None, "", False):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace(" ", "T")
        # `+0000` -> `+00:00`. Jira omits the colon; every stdlib parser wants it.
        text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text.replace("Z", "+00:00"))
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return str(value)
    if dt.tzinfo is not None:
        from datetime import UTC

        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


@dataclass
class Diff:
    """What one run owes.

    `stale` is per entity kind, and each entry is `(site, key)` rather than a bare
    key: two tenants can both hold a project called `ODOO`, so a key alone no
    longer says which record is meant.

    `gone` is lane-wide but bounded to the sites this run actually read.
    """

    stale: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    gone: list[str] = field(default_factory=list)
    unchanged: int = 0
    # Records in the lane belonging to a site this run did not read. Counted so a
    # misconfiguration is visible: a run reporting thousands of foreign records is one
    # whose JIRA_URLS lost a tenant.
    foreign: int = 0
    # uid → label, for the gone ones. A deletion leaves only a uid, and the
    # state is the only thing that still knows what it was.
    labels: dict[str, str] = field(default_factory=dict)

    @property
    def changed_count(self) -> int:
        return sum(len(v) for v in self.stale.values())

    def is_empty(self) -> bool:
        return not self.changed_count and not self.gone


def compare(
    source: dict[str, tuple[str, str, str | None]],
    digest: list[dict[str, Any]],
    sites: set[str] | None = None,
) -> Diff:
    """Diff two projections.

    `source` maps uid → (entity kind, Jira key, version). `digest` is
    `[{uid, version, label, deleted}]`, everything the state holds for this lane.

    `sites` are the tenant slugs this run actually read. **A record belonging to
    any other site is never a deletion**, because the source for it was not
    consulted: `mirror_digest` is lane-wide, so one tenant's run sees every
    tenant's records and would otherwise tombstone all of them. Passing `None`
    keeps the old single-site behaviour, where every uid in the lane was in scope
    by construction.

    The same guard covers a site *removed* from the configuration. Dropping a
    tenant from `JIRA_URLS` stops it being read; it must not delete what was read
    before, which is the `unreachable`-is-not-`absent` rule applied to a config
    change rather than an outage.

    Deletions are computed lane-wide rather than per kind, matching the Odoo
    sync. It matters less here — an issue does not become a project — but the
    property that makes it right there makes it harmless here, and two
    reconcilers that differ in a subtle way are worse than one shape used twice.
    """
    diff = Diff()
    held_versions = {r["uid"]: r["version"] for r in digest}
    diff.labels = {r["uid"]: r["label"] for r in digest}

    for uid, (kind, jira_key, ver) in source.items():
        m = _SOURCE_UID.match(uid)
        site = m.group("site") if m else ""
        held = held_versions.get(uid, _ABSENT)
        if held is _ABSENT or version(held) != ver:
            diff.stale.setdefault(kind, []).append((site, jira_key))
        else:
            diff.unchanged += 1

    already_gone = {r["uid"] for r in digest if r.get("deleted")}
    for uid in held_versions:
        if uid in source:
            continue
        m = _SOURCE_UID.match(uid)
        if not m:
            # Synthesised by the writer, never read from a record. The source
            # cannot be missing what it never had.
            continue
        if sites is not None and m.group("site") not in sites:
            # Another tenant's record. This run did not ask its source anything,
            # so it has learned nothing about whether it still exists.
            diff.foreign += 1
            continue
        if uid in already_gone:
            # Tombstoned on an earlier run. It stays in the graph and stays
            # absent from the source, so without this it is "newly gone" every
            # night — the write is idempotent and the announcement is not.
            continue
        diff.gone.append(uid)

    diff.gone.sort()
    log.info("diff", changed=diff.changed_count, gone=len(diff.gone),
             unchanged=diff.unchanged, foreign=diff.foreign,
             by_kind={k: len(v) for k, v in diff.stale.items()})
    return diff


class _Absent:
    """Distinguishes 'the state has no such uid' from 'it has one with no version'."""


_ABSENT = _Absent()
