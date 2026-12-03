"""Calendar sync state in Firestore.

Four collections, in the reader's own project (beside `mailbox_state`):

  calendar_mailboxes/{mailbox}         the syncToken; whether the first full
                                       sync (the silent seed) has run
  calendar_event_ids/{mailbox}:{id}    a mailbox's event id -> the meeting's
                                       iCalUID. A cancellation in an
                                       incremental sync carries little more
                                       than its id, so this is how it is
                                       recognised.
  calendar_meetings/{key hash}         the last published snapshot of a
                                       meeting, shared by every mailbox — the
                                       cross-attendee dedupe
  calendar_reminders/{key hash}-{start} "starting soon" already sent

A snapshot holds a meeting's title, times, attendees, place and the digest of
its description, never the description itself. It lives where the credential
that read it lives, so it widens nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from google.cloud import firestore

MAILBOXES = "calendar_mailboxes"
EVENT_IDS = "calendar_event_ids"
MEETINGS = "calendar_meetings"
REMINDERS = "calendar_reminders"


@dataclass
class CalendarMailbox:
    email: str
    sync_token: str | None = None
    # True once the first full sync has stored what was already on the
    # calendar. Before that, nothing is published: go-live is not a flood of
    # "created" for every meeting that already existed (an earlier decision's forward-only,
    # applied to calendars).
    seeded: bool = False


class CalendarStore:
    def __init__(self, project_id: str) -> None:
        self._db = firestore.AsyncClient(project=project_id)

    async def get_mailbox(self, email: str) -> CalendarMailbox:
        snap = await self._db.collection(MAILBOXES).document(email.lower()).get()
        d = (snap.to_dict() or {}) if snap.exists else {}
        return CalendarMailbox(
            email=email.lower(),
            sync_token=d.get("sync_token"),
            seeded=bool(d.get("seeded")),
        )

    async def save_mailbox(
        self, email: str, *, sync_token: str | None, full_sync: bool = False
    ) -> None:
        now = datetime.now(UTC)
        payload: dict = {"sync_token": sync_token, "seeded": True, "last_success_at": now}
        if full_sync:
            payload["last_full_sync_at"] = now
        await self._db.collection(MAILBOXES).document(email.lower()).set(payload, merge=True)

    async def record_resync(self, email: str) -> None:
        await self._db.collection(MAILBOXES).document(email.lower()).set(
            {"resync_count": firestore.Increment(1), "last_resync_at": datetime.now(UTC)},
            merge=True,
        )

    @staticmethod
    def _id_doc(email: str, event_id: str) -> str:
        return f"{email.lower()}:{event_id}"

    async def get_ical_uids(self, email: str, event_ids: list[str]) -> dict[str, str]:
        if not event_ids:
            return {}
        refs = [
            self._db.collection(EVENT_IDS).document(self._id_doc(email, i)) for i in event_ids
        ]
        out: dict[str, str] = {}
        async for snap in self._db.get_all(refs):
            if snap.exists and (snap.to_dict() or {}).get("ical_uid"):
                out[snap.id.split(":", 1)[1]] = snap.to_dict()["ical_uid"]
        return out

    async def put_ical_uids(self, email: str, mapping: dict[str, str]) -> None:
        items = list(mapping.items())
        # Firestore caps a batch at 500 writes.
        for i in range(0, len(items), 400):
            batch = self._db.batch()
            for event_id, ical in items[i : i + 400]:
                batch.set(
                    self._db.collection(EVENT_IDS).document(self._id_doc(email, event_id)),
                    {"ical_uid": ical, "mailbox": email.lower()},
                )
            await batch.commit()

    async def get_snapshot(self, key_hash: str) -> dict | None:
        snap = await self._db.collection(MEETINGS).document(key_hash).get()
        return snap.to_dict() if snap.exists else None

    async def put_snapshot(self, key_hash: str, snapshot: dict) -> None:
        await self._db.collection(MEETINGS).document(key_hash).set(
            {**snapshot, "seen_at": datetime.now(UTC)}
        )

    async def reminded(self, marker: str) -> bool:
        snap = await self._db.collection(REMINDERS).document(marker).get()
        return snap.exists

    async def mark_reminded(self, marker: str) -> None:
        await self._db.collection(REMINDERS).document(marker).set(
            {"sent_at": datetime.now(UTC)}
        )

    async def close(self) -> None:
        self._db.close()
