"""Per-mailbox sync state in Firestore.

One document per mailbox. This is the only durable state the ingest side owns,
and it exists to answer three questions:

  * where did we get to?          (history_id, last_internal_date)
  * when does the watch lapse?    (watch_expiry)
  * is this mailbox still flowing? (last_notification_at — the freshness signal
    that catches a silently expired watch, which produces no error at all)

`recent_ids` is a bounded cache of the most recently ingested Gmail ids. It
lets a recovery reconcile skip the expensive part — one messages.get per
message — for anything already seen. Bounded so the document cannot grow
past Firestore's 1 MiB limit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import structlog
from google.cloud import firestore

log = structlog.get_logger(__name__)

COLLECTION = "mailbox_state"

# Roughly a month of mail for a busy mailbox, ~32 KB serialized.
RECENT_IDS_CAP = 2000


@dataclass
class MailboxState:
    email: str
    history_id: str | None = None
    watch_expiry: datetime | None = None
    last_success_at: datetime | None = None
    last_notification_at: datetime | None = None
    last_full_sync_at: datetime | None = None
    # Newest internalDate ingested. The lower bound for a bounded reconcile.
    last_internal_date: datetime | None = None
    org_unit_path: str | None = None
    status: str = "active"  # active | excluded | suspended | unavailable
    resync_count: int = 0
    recent_ids: list[str] = field(default_factory=list)

    @property
    def needs_backfill(self) -> bool:
        return self.history_id is None

    def watch_expires_within(self, days: int) -> bool:
        if self.watch_expiry is None:
            return True
        return self.watch_expiry <= datetime.now(UTC) + timedelta(days=days)


def _to_dt(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    return None


class StateStore:
    def __init__(self, project_id: str) -> None:
        self._db = firestore.AsyncClient(project=project_id)

    def _doc(self, email: str):
        return self._db.collection(COLLECTION).document(email.lower())

    async def get(self, email: str) -> MailboxState:
        snap = await self._doc(email).get()
        if not snap.exists:
            return MailboxState(email=email.lower())
        d = snap.to_dict() or {}
        return MailboxState(
            email=email.lower(),
            history_id=d.get("history_id"),
            watch_expiry=_to_dt(d.get("watch_expiry")),
            last_success_at=_to_dt(d.get("last_success_at")),
            last_notification_at=_to_dt(d.get("last_notification_at")),
            last_full_sync_at=_to_dt(d.get("last_full_sync_at")),
            last_internal_date=_to_dt(d.get("last_internal_date")),
            org_unit_path=d.get("org_unit_path"),
            status=d.get("status", "active"),
            resync_count=int(d.get("resync_count") or 0),
            recent_ids=list(d.get("recent_ids") or []),
        )

    async def upsert_identity(
        self, email: str, org_unit_path: str | None, status: str
    ) -> None:
        """Record a mailbox's existence and OU. Called by the directory sync."""
        await self._doc(email).set(
            {
                "email": email.lower(),
                "org_unit_path": org_unit_path,
                "status": status,
                "identity_seen_at": datetime.now(UTC),
            },
            merge=True,
        )

    async def save_checkpoint(
        self,
        email: str,
        *,
        history_id: str,
        newest_internal_date: datetime | None = None,
        new_ids: list[str] | None = None,
        full_sync: bool = False,
    ) -> None:
        """Advance the checkpoint after a successful sync."""
        payload: dict = {
            "history_id": history_id,
            "last_success_at": datetime.now(UTC),
            "status": "active",
        }
        if full_sync:
            payload["last_full_sync_at"] = datetime.now(UTC)

        if new_ids:
            current = await self.get(email)
            merged = list(dict.fromkeys([*new_ids, *current.recent_ids]))[:RECENT_IDS_CAP]
            payload["recent_ids"] = merged

        if newest_internal_date is not None:
            current_state = await self.get(email)
            prior = current_state.last_internal_date
            # Only ever move forward, so an out-of-order page cannot rewind
            # the reconcile floor.
            if prior is None or newest_internal_date > prior:
                payload["last_internal_date"] = newest_internal_date

        await self._doc(email).set(payload, merge=True)

    async def save_watch(self, email: str, expiration_ms: int, history_id: str | None) -> None:
        payload: dict = {
            "watch_expiry": datetime.fromtimestamp(expiration_ms / 1000, tz=UTC),
            "watch_registered_at": datetime.now(UTC),
        }
        # watch() returns the mailbox's current historyId. For a brand-new
        # mailbox this seeds the checkpoint so the first delta has an anchor.
        if history_id:
            payload.setdefault("history_id", history_id)
        await self._doc(email).set(payload, merge=True)

    async def touch_notification(self, email: str) -> None:
        """Record that Gmail pushed for this mailbox — the freshness heartbeat."""
        await self._doc(email).set(
            {"last_notification_at": datetime.now(UTC)}, merge=True
        )

    async def record_resync(self, email: str) -> None:
        await self._doc(email).set(
            {
                "resync_count": firestore.Increment(1),
                "last_resync_at": datetime.now(UTC),
            },
            merge=True,
        )

    async def mark_status(self, email: str, status: str) -> None:
        await self._doc(email).set({"status": status}, merge=True)

    # -- queries used by the cron jobs ------------------------------------

    async def active_mailboxes(self) -> list[MailboxState]:
        out: list[MailboxState] = []
        query = self._db.collection(COLLECTION).where(
            filter=firestore.FieldFilter("status", "==", "active")
        )
        async for snap in query.stream():
            out.append(await self.get(snap.id))
        return out

    async def stale_mailboxes(self, hours: int) -> list[MailboxState]:
        """Active mailboxes with no push notification recently.

        This is the query that catches a lapsed watch. A lapsed watch throws
        no error anywhere, so absence of signal is the only detectable symptom.
        """
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        stale: list[MailboxState] = []
        for m in await self.active_mailboxes():
            if m.last_notification_at is None or m.last_notification_at < cutoff:
                stale.append(m)
        return stale

    async def close(self) -> None:
        self._db.close()
