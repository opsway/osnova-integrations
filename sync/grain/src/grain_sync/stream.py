"""The `grain-ingested` stream: what changed about a recording, for consumers outside the graph.

grain-sync is the only component that reads Grain ("one reader;
consumers filter"), and since Mycelium's retirement this stream is all it does:
one record per fact change about a recording, for osnova-connector, which maps them to
OSNOVA's Mind. The graph writes, the transcript-bearing `grain-changed` topic and Fleet's
doorbell are gone.

This record carries **no transcript and no highlights** — the title, times, participants, the
link, Grain's own summary and action items, and the calendar invitation's id.
`tests/test_stream.py` fails if a transcript ever reaches it.

**Kinds.** `recorded` (first time this stream sees a recording; its notes ride along when Grain
has written them), `notes` (Grain's summary or action items appeared or changed later),
`updated` (a stored field moved: a title, a time, the participants, the share state) and
`deleted` (gone from a full listing). The stream publishes every fact change; consumers filter
(the connector takes `recorded` and `notes`). A kind is a contract: a consumer ignores kinds it
does not know.

**No flood at go-live.** A recording nothing has published before is `recorded` only once the
stream is *seeded* — after its first full listing (the nightly sweep). Until then every
recording it lists is a silent baseline: its digests are remembered and nothing is published.
(While the graph existed, a recording the graph did not hold yet was published even before
seeding; with the graph gone there is nothing to tell history from news until the sweep.)

**A baseline date for what the stream newly sees.** `BASELINE_BEFORE` (an ISO date, empty by
default) makes the same silent baseline of a recording the stream has never seen whose start is
before that date, on any run, seeded or not: its digests are remembered, nothing is published,
and its later changes publish as usual. It is for a seeded stream that suddenly sees more — the
Workspace Access Token listed older recordings the personal token could not; restricted
recordings let in by `SKIP_RESTRICTED=false` — whose older recordings are history. Passed for
one execution (`gcloud run jobs execute --update-env-vars`), or set on the job from the
settings, so every scheduled run holds that history back.

**Deletions come from the state.** On a full listing, a recording remembered and not deleted
that the listing no longer holds is `deleted`: deleted in Grain, or — only where
`SKIP_RESTRICTED` drops restricted recordings from the listing — newly restricted. With them
kept, a recording that becomes restricted is still listed, and its new share state is
`updated`, not a deletion. If more than `MAX_GONE_SHARE` of what is remembered vanished at
once, the run halts instead: a workspace token downgraded to personal scope lists a handful and
every other recording would read as deleted (§5.7 guardrail 2, which used to count the graph's
meetings).

**State** is one Firestore document per recording, in grain-sync's own project: the digests
last published (`version`, `notes_version`) and nothing else — no title, no summary, no
address. It is written only after the publish has been confirmed, so a failed run republishes
the same event ids next time and Mind, which skips ids it has seen, keeps one.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import structlog

from .config import Settings

log = structlog.get_logger("grain_sync.stream")

SCHEMA_VERSION = 1
RECORDED = "recorded"
NOTES = "notes"
UPDATED = "updated"
DELETED = "deleted"
KINDS = (RECORDED, NOTES, UPDATED, DELETED)
# Grain's own reading of the call. Bounded so one runaway summary cannot make a message huge;
# measured on 155 recent recordings: median ~4 KB, largest ~9 KB.
SUMMARY_MAX = 50_000
ACTION_ITEMS_MAX = 100
ACTION_ITEM_MAX = 2_000


def _text(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def summary_of(node: dict[str, Any]) -> str | None:
    """Grain's AI summary: `{"text": …}` (API 2025-10-31 and 2026-10-01); a string tolerated."""
    raw = node.get("ai_summary")
    if isinstance(raw, dict):
        raw = raw.get("text") or raw.get("summary")
    text = _text(raw) if isinstance(raw, str) else None
    return text[:SUMMARY_MAX] if text else None


def _assignee(value: object) -> dict[str, str] | None:
    if isinstance(value, dict):
        name, email = _text(value.get("name")), _text(value.get("email"))
        out = {k: v for k, v in (("name", name), ("email", email.lower() if email else None))
               if v}
        return out or None
    name = _text(value) if isinstance(value, str) else None
    return {"name": name} if name else None


def action_items_of(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Grain's action items: `[{text, status, assignee, timestamp}]`, normalised."""
    out: list[dict[str, Any]] = []
    for item in node.get("ai_action_items") or []:
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            continue
        text = _text(item.get("text") or item.get("description"))
        if not text:
            continue
        entry: dict[str, Any] = {"text": text[:ACTION_ITEM_MAX]}
        who = _assignee(item.get("assignee"))
        if who:
            entry["assignee"] = who
        if _text(item.get("status")):
            entry["status"] = _text(item.get("status"))
        out.append(entry)
        if len(out) >= ACTION_ITEMS_MAX:
            break
    return out


def sensitivity_rules_of(node: dict[str, Any]) -> list[str]:
    """The distinct rule names in `sensitivity_matches`, sorted."""
    names = {_text(m.get("rule_name")) for m in node.get("sensitivity_matches") or []
             if isinstance(m, dict)}
    return sorted(n for n in names if n)


def notes_version(summary: str | None, items: list[dict[str, Any]]) -> str | None:
    """A digest of what a reader of the notes would read: the summary and each item's text and
    assignee. Not an item's status or timestamp — ticking an item off is not new notes."""
    if not summary and not items:
        return None
    material = {
        "summary": summary or "",
        "items": [[i["text"], i.get("assignee") or {}] for i in items],
    }
    blob = json.dumps(material, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def _person(name: str | None, email: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if name:
        out["name"] = name
    if email:
        out["email"] = email.lower()
    return out


def build_record(s: Settings, node: dict[str, Any], kind: str, observed_at: datetime,
                 *, notes_first: bool = False) -> dict[str, Any]:
    """One recording as the stream publishes it. Pure.

    Built from the same normalisation the graph uses (`ingest.to_meeting`), so participants
    are the graph's: bots, rooms and dial-ins out, an addressless twin folded into its
    addressed row. The transcript, highlights and the recording verbatim are not here.
    """
    from .ingest import participants_of, recorders_of, to_meeting

    meeting, accounts = to_meeting(s, node, participants_of(node, s.rooms))
    by_uid = {uid: a for uid, a in accounts.items()}
    recorders = [_person(r.name, r.email) for r in recorders_of(node, s.rooms)]
    participants: list[dict[str, Any]] = []
    for uid in meeting.attendee_uids:
        a = by_uid.get(uid)
        if a:
            participants.append({**_person(a.name, a.email), "attended": True})
    for uid in meeting.invited_uids:
        a = by_uid.get(uid)
        if a:
            participants.append({**_person(a.name, a.email), "attended": False})
    calendar = node.get("calendar_event") or {}
    summary = summary_of(node)
    items = action_items_of(node)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "recording_id": meeting.recording_id,
        # The graph's uid for the same meeting (`grain:<ws>:meeting:<id>`).
        "uid": meeting.uid,
        "workspace": meeting.workspace,
        "title": meeting.name,
        "started_at": meeting.started_at.isoformat() if meeting.started_at else None,
        "ended_at": meeting.ended_at.isoformat() if meeting.ended_at else None,
        "duration_ms": meeting.duration_ms,
        "url": meeting.url,
        # Whoever captured it — always a workspace user with an address.
        "owner": recorders[0] if recorders else None,
        "recorders": recorders,
        "participants": participants,
        # Names Grain gave no address for: shown, never keyed.
        "unresolved_participants": meeting.unresolved_participants,
        "participant_scope": meeting.participant_scope,
        "capture_source": meeting.capture_source,
        "share_state": meeting.share_state,
        # Grain's own classification (`sensitive` / `not_sensitive` / `not_classified`),
        # passed on for consumers to weigh; nobody drops on it.
        "sensitivity": _text(node.get("sensitivity")),
        # The names of the rules that classified it (`Material Financials`, …): never the
        # snippet or label, which the client cuts before anything else sees the recording.
        "sensitivity_rules": sensitivity_rules_of(node),
        "tags": meeting.tags,
        # The calendar invitation behind the recording, where Grain matched one. Google's
        # iCalUID, so a consumer can join it to the calendar reader's meeting.
        "ical_uid": meeting.ical_uid,
        "scheduled_start": _text(calendar.get("scheduled_start_datetime")),
        "scheduled_end": _text(calendar.get("scheduled_end_datetime")),
        "summary": summary,
        "action_items": items,
        "notes_version": notes_version(summary, items),
        # True on `notes` when no notes had been published before.
        "notes_first": notes_first,
        # The graph's digest of the stored fields (reconcile.version_of): `updated` moves it.
        "version": meeting.version,
        "observed_at": observed_at.isoformat(),
    }


def deleted_record(s: Settings, recording_id: str, observed_at: datetime) -> dict[str, Any]:
    """A recording gone from a full listing: identity only."""
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": DELETED,
        "recording_id": recording_id,
        "uid": s.meeting_uid(recording_id),
        "workspace": s.grain_workspace,
        "observed_at": observed_at.isoformat(),
    }


# --- state ------------------------------------------------------------------------------


class StreamState(Protocol):
    def seeded(self) -> bool: ...
    def mark_seeded(self) -> None: ...
    def get_many(self, recording_ids: Iterable[str]) -> dict[str, dict[str, Any]]: ...
    def put_many(self, docs: dict[str, dict[str, Any]]) -> None: ...
    def deleted_flags(self) -> dict[str, bool]:
        """Every remembered recording id, and whether it was announced deleted."""
        ...


class MemoryState:
    """For tests and dry runs."""

    def __init__(self, docs: dict[str, dict[str, Any]] | None = None,
                 seeded: bool = False) -> None:
        self.docs = dict(docs or {})
        self._seeded = seeded
        self.writes = 0

    def seeded(self) -> bool:
        return self._seeded

    def mark_seeded(self) -> None:
        self._seeded = True

    def get_many(self, recording_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        return {r: dict(self.docs[r]) for r in recording_ids if r in self.docs}

    def put_many(self, docs: dict[str, dict[str, Any]]) -> None:
        for rid, doc in docs.items():
            self.docs[rid] = {**self.docs.get(rid, {}), **doc}
            self.writes += 1

    def deleted_flags(self) -> dict[str, bool]:
        return {rid: bool(d.get("deleted")) for rid, d in self.docs.items()}


class FirestoreState:
    """`grain_recordings/{recording id}` and `grain_stream/meta`, in a database of its own."""

    RECORDINGS = "grain_recordings"
    META = "grain_stream"
    BATCH = 400

    def __init__(self, project_id: str, database: str) -> None:
        from google.cloud import firestore

        self._db = firestore.Client(project=project_id or None, database=database)

    def seeded(self) -> bool:
        snap = self._db.collection(self.META).document("meta").get()
        return bool(snap.exists and (snap.to_dict() or {}).get("seeded"))

    def mark_seeded(self) -> None:
        self._db.collection(self.META).document("meta").set(
            {"seeded": True, "seeded_at": datetime.now(UTC)}, merge=True)

    def get_many(self, recording_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(recording_ids))
        out: dict[str, dict[str, Any]] = {}
        col = self._db.collection(self.RECORDINGS)
        for i in range(0, len(ids), 300):
            refs = [col.document(r) for r in ids[i:i + 300]]
            for snap in self._db.get_all(refs):
                if snap.exists:
                    out[snap.id] = snap.to_dict() or {}
        return out

    def put_many(self, docs: dict[str, dict[str, Any]]) -> None:
        col = self._db.collection(self.RECORDINGS)
        items = list(docs.items())
        for i in range(0, len(items), self.BATCH):
            batch = self._db.batch()
            for rid, doc in items[i:i + self.BATCH]:
                batch.set(col.document(rid), doc, merge=True)
            batch.commit()

    def deleted_flags(self) -> dict[str, bool]:
        # One field per document, on full listings only (nightly): one read per recording.
        col = self._db.collection(self.RECORDINGS)
        return {snap.id: bool((snap.to_dict() or {}).get("deleted"))
                for snap in col.select(["deleted"]).stream()}


# --- the decision -------------------------------------------------------------------------


def _started_before(started_at: str | None, cutoff: datetime | None) -> bool:
    """Whether a record's `started_at` is before `BASELINE_BEFORE`. No cutoff, or no start,
    is False: the recording is treated as today."""
    if cutoff is None or not started_at:
        return False
    at = datetime.fromisoformat(started_at)
    return (at if at.tzinfo else at.replace(tzinfo=UTC)) < cutoff


@dataclass
class Plan:
    records: list[dict[str, Any]] = field(default_factory=list)
    writes: dict[str, dict[str, Any]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    seed: bool = False

    def count(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1


def plan(s: Settings, nodes: list[dict[str, Any]], *, state: dict[str, dict[str, Any]],
         seeded: bool, held_uids: set[str], full_listing: bool, gone_uids: Iterable[str],
         now: datetime) -> Plan:
    """What to publish and what to remember. Pure: the caller reads and writes the state.

    `nodes` are the recordings this run listed and kept (restricted ones already dropped where
    `SKIP_RESTRICTED` is on);
    `held_uids` the meetings to treat as history while unseeded (every listed one, since the
    graph's retirement); `gone_uids` the meeting uids a full listing found absent.
    `BASELINE_BEFORE` (`s.baseline_cutoff`) also makes history of a never-seen recording
    that started before it, seeded or not.
    """
    out = Plan()
    cutoff = s.baseline_cutoff
    stamp = now.isoformat()
    for node in nodes:
        rid = str(node.get("id") or "")
        if not rid:
            continue
        st = state.get(rid)
        if st is None or st.get("deleted"):
            uid = s.meeting_uid(rid)
            rec = build_record(s, node, RECORDED, now)
            if st is None and ((not seeded and uid in held_uids)
                               or _started_before(rec["started_at"], cutoff)):
                # Go-live, or BASELINE_BEFORE: this meeting is history, so Mind would be
                # hearing history. Remember it; publish nothing. Its later changes are
                # `updated` / `notes` like any remembered recording's.
                out.writes[rid] = {"version": rec["version"],
                                   "notes_version": rec["notes_version"],
                                   "baseline": True, "deleted": False, "seen_at": stamp}
                out.count("baseline")
                continue
            out.records.append(rec)
            out.writes[rid] = {"version": rec["version"], "notes_version": rec["notes_version"],
                               "baseline": False, "deleted": False, "seen_at": stamp,
                               "published_at": stamp}
            out.count(RECORDED)
            continue

        rec_notes = None
        current = build_record(s, node, UPDATED, now)
        doc: dict[str, Any] = {}
        if current["notes_version"] and current["notes_version"] != st.get("notes_version"):
            rec_notes = build_record(s, node, NOTES, now,
                                     notes_first=not st.get("notes_version"))
            out.records.append(rec_notes)
            doc["notes_version"] = current["notes_version"]
            out.count(NOTES)
        if current["version"] != st.get("version"):
            out.records.append(current)
            doc["version"] = current["version"]
            out.count(UPDATED)
        if doc:
            doc["published_at"] = stamp
            out.writes[rid] = doc

    for uid in gone_uids:
        rid = uid.rsplit(":", 1)[-1]
        st = state.get(rid)
        if st is None or st.get("deleted"):
            continue
        out.records.append(deleted_record(s, rid, now))
        out.writes[rid] = {"deleted": True, "published_at": stamp}
        out.count(DELETED)

    # Seeded once a full listing has been remembered: from then on, a recording this stream
    # has never seen is new.
    out.seed = full_listing and not seeded
    return out


class Stream:
    """Publishes a run's plan and then remembers it. Built by `__main__` when configured."""

    def __init__(self, state: StreamState, publish: Any, flush: Any = None) -> None:
        self._state = state
        self._publish = publish
        self._flush = flush

    def run(self, s: Settings, nodes: list[dict[str, Any]], *, full_listing: bool,
            now: datetime | None = None, dry_run: bool = False) -> dict[str, int]:
        ids = [str(n.get("id")) for n in nodes if n.get("id")]
        seeded = self._state.seeded()

        gone: list[str] = []
        if full_listing:
            # A full listing is the only one that can say a recording is gone.
            listed = set(ids)
            flags = self._state.deleted_flags()
            live = [rid for rid, deleted in flags.items() if not deleted]
            gone = sorted(rid for rid in live if rid not in listed)
            if live and gone and len(gone) / len(live) > s.max_gone_share:
                from .ingest import SourceCollapsed

                raise SourceCollapsed(
                    f"{len(gone)} of {len(live)} recordings this stream remembers are absent "
                    f"from this listing ({len(gone) / len(live):.0%}). Grain deletion is a "
                    "per-recording act somebody performs by hand, so that is an access or token "
                    "problem — most likely a personal token where a workspace one is needed "
                    ". Nothing has been published.")

        state = self._state.get_many(ids + gone)
        # Unseeded, everything listed is history: remember it, publish nothing (module doc).
        held_uids = set() if seeded else {s.meeting_uid(rid) for rid in ids}
        p = plan(s, nodes, state=state, seeded=seeded, held_uids=held_uids,
                 full_listing=full_listing, gone_uids=[s.meeting_uid(r) for r in gone],
                 now=now or datetime.now(UTC))
        if dry_run:
            log.info("stream (dry run) — nothing published or remembered",
                     would_publish=len(p.records), would_remember=len(p.writes),
                     would_baseline=p.counts.get("baseline", 0),
                     baseline_before=s.baseline_before or None, seeded=seeded,
                     **{k.replace(" ", "_"): v for k, v in p.counts.items()})
            return {f"stream {k}": v for k, v in p.counts.items()}
        for record in p.records:
            self._publish(record)
        if self._flush:
            self._flush()
        # Only after every publish is confirmed: a failure above leaves the state as it was, so
        # the next run publishes the same ids again and Mind keeps one.
        if p.writes:
            self._state.put_many(p.writes)
        if p.seed:
            self._state.mark_seeded()
        log.info("stream", published=len(p.records), remembered=len(p.writes),
                 seeded=seeded or p.seed, **{k.replace(" ", "_"): v for k, v in p.counts.items()})
        return {f"stream {k}": v for k, v in p.counts.items()}
