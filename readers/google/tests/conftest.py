"""In-memory fakes so the whole ingest path is testable without GCP."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest

from google_reader.config import Settings
from google_reader.gmail import HistoryPage, HistoryTooOldError
from google_reader.state import RECENT_IDS_CAP, MailboxState


@pytest.fixture
def settings() -> Settings:
    return Settings(
        identity_project_id="test-ident",
        reader_sa_email="mail-reader@test-ident.iam.gserviceaccount.com",
        topic_project_id="test-graph",
        gmail_push_topic="projects/test-ident/topics/gmail-changes",
        workspace_domain="example.com",
        directory_admin_email="admin@example.com",
        excluded_org_units="/Excluded,/Shared",
        reconcile_lookback_days=14,
        initial_backfill_days=730,
    )


def make_raw(
    msg_id: str,
    *,
    days_ago: int = 0,
    minutes_ago: int = 0,
    subject: str = "hello",
    sender: str = "alice@example.com",
    to: str = "bob@client.com",
    thread: str = "t1",
    body: str | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    labels: list[str] | None = None,
) -> dict:
    when = datetime.now(UTC) - timedelta(days=days_ago, minutes=minutes_ago)
    headers = [
        {"name": "From", "value": sender},
        {"name": "To", "value": to},
        {"name": "Subject", "value": subject},
        {"name": "Message-ID", "value": f"<{msg_id}@mail.example.com>"},
    ]
    if in_reply_to:
        headers.append({"name": "In-Reply-To", "value": f"<{in_reply_to}>"})
    if references:
        headers.append(
            {"name": "References", "value": " ".join(f"<{r}>" for r in references)}
        )
    payload: dict = {"headers": headers}
    if body is not None:
        payload["mimeType"] = "text/plain"
        payload["body"] = {
            "data": base64.urlsafe_b64encode(body.encode()).decode(),
            "size": len(body),
        }
    return {
        "id": msg_id,
        "threadId": thread,
        "internalDate": str(int(when.timestamp() * 1000)),
        "labelIds": labels if labels is not None else ["INBOX"],
        "sizeEstimate": 4242,
        "payload": payload,
    }


class FakeGmail:
    """Records call order, because one bug this suite guards is an ordering bug."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.profile_history_id = "9000"
        # msg_id -> raw metadata
        self.messages: dict[str, dict] = {}
        # ordered newest-first, as Gmail returns them
        self.list_pages: list[list[str]] = []
        self.history_pages: list[HistoryPage] = []
        self.history_raises: Exception | None = None
        # thread_id -> threads.get response
        self.threads: dict[str, dict] = {}
        self.thread_raises: Exception | None = None
        # id -> name, as users.labels.list returns them
        self.labels: dict[str, str] = {}
        self.watch_response = {
            "historyId": "9000",
            "expiration": str(int((datetime.now(UTC) + timedelta(days=7)).timestamp() * 1000)),
        }

    async def get_profile(self, user: str) -> dict:
        self.calls.append(("get_profile", user))
        return {"emailAddress": user, "historyId": self.profile_history_id}

    async def get_message(self, user: str, message_id: str) -> dict:
        self.calls.append(("get_metadata", message_id))
        if message_id not in self.messages:
            raise KeyError(message_id)
        return self.messages[message_id]

    # Alias kept so tests can assert either call name.
    async def get_metadata(self, user: str, message_id: str) -> dict:
        return await self.get_message(user, message_id)

    async def list_labels(self, user: str) -> dict[str, str]:
        self.calls.append(("list_labels", user))
        return dict(self.labels)

    async def get_thread(self, user: str, thread_id: str) -> dict:
        self.calls.append(("get_thread", thread_id))
        if self.thread_raises is not None:
            raise self.thread_raises
        return self.threads.get(thread_id, {"id": thread_id, "messages": []})

    async def get_thread_headers(self, user: str, thread_id: str, headers) -> dict:
        self.calls.append(("get_thread_headers", thread_id))
        if self.thread_raises is not None:
            raise self.thread_raises
        return self.threads.get(thread_id, {"id": thread_id, "messages": []})

    async def list_message_ids(
        self, user: str, *, page_token=None, max_results=500, label_ids=None, q=None
    ):
        self.calls.append(("list_message_ids", page_token or "first"))
        self.last_q = q
        idx = 0 if page_token is None else int(page_token)
        if idx >= len(self.list_pages):
            return [], None
        page = self.list_pages[idx]
        next_token = str(idx + 1) if idx + 1 < len(self.list_pages) else None
        return page, next_token

    async def history(self, user: str, start_history_id: str, *, page_token=None):
        self.calls.append(("history", start_history_id))
        if self.history_raises is not None:
            raise self.history_raises
        idx = 0 if page_token is None else int(page_token)
        if idx >= len(self.history_pages):
            return HistoryPage(
                added=[],
                next_page_token=None,
                history_id=self.profile_history_id,
            )
        return self.history_pages[idx]

    async def watch(self, user: str, topic: str) -> dict:
        self.calls.append(("watch", user))
        return self.watch_response

    async def stop_watch(self, user: str) -> None:
        self.calls.append(("stop_watch", user))

    # helpers
    def first_index(self, op: str) -> int:
        for i, (name, _) in enumerate(self.calls):
            if name == op:
                return i
        return -1


class FakeState:
    def __init__(self) -> None:
        self.docs: dict[str, MailboxState] = {}
        self.resyncs: list[str] = []
        self.checkpoints: list[dict] = []

    async def get(self, email: str) -> MailboxState:
        return self.docs.get(email.lower(), MailboxState(email=email.lower()))

    async def upsert_identity(self, email, org_unit_path, status):
        st = await self.get(email)
        st.org_unit_path = org_unit_path
        st.status = status
        self.docs[email.lower()] = st

    async def save_checkpoint(
        self, email, *, history_id, newest_internal_date=None, new_ids=None, full_sync=False
    ):
        st = await self.get(email)
        st.history_id = history_id
        st.last_success_at = datetime.now(UTC)
        st.status = "active"
        if full_sync:
            st.last_full_sync_at = datetime.now(UTC)
        if new_ids:
            st.recent_ids = list(dict.fromkeys([*new_ids, *st.recent_ids]))[:RECENT_IDS_CAP]
        if newest_internal_date is not None and (
            st.last_internal_date is None or newest_internal_date > st.last_internal_date
        ):
            st.last_internal_date = newest_internal_date
        self.docs[email.lower()] = st
        self.checkpoints.append({"email": email, "history_id": history_id})

    async def save_watch(self, email, expiration_ms, history_id):
        st = await self.get(email)
        st.watch_expiry = datetime.fromtimestamp(expiration_ms / 1000, tz=UTC)
        if history_id and st.history_id is None:
            st.history_id = history_id
        self.docs[email.lower()] = st

    async def touch_notification(self, email):
        st = await self.get(email)
        st.last_notification_at = datetime.now(UTC)
        self.docs[email.lower()] = st

    async def record_resync(self, email):
        self.resyncs.append(email)
        st = await self.get(email)
        st.resync_count += 1
        self.docs[email.lower()] = st

    async def mark_status(self, email, status):
        st = await self.get(email)
        st.status = status
        self.docs[email.lower()] = st

    async def active_mailboxes(self):
        return [s for s in self.docs.values() if s.status == "active"]

    async def stale_mailboxes(self, hours):
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        return [
            s
            for s in await self.active_mailboxes()
            if s.last_notification_at is None or s.last_notification_at < cutoff
        ]

    async def close(self):
        pass


class FakePublisher:
    def __init__(self) -> None:
        self.messages: list = []

    async def publish_messages(self, records):
        self.messages.extend(records)
        return len(records)


@pytest.fixture
def fake_gmail() -> FakeGmail:
    return FakeGmail()


@pytest.fixture
def fake_state() -> FakeState:
    return FakeState()


@pytest.fixture
def fake_publisher() -> FakePublisher:
    return FakePublisher()


@pytest.fixture
def ingestor(fake_gmail, fake_state, fake_publisher, settings):
    from google_reader.ingest import Ingestor

    return Ingestor(fake_gmail, fake_state, fake_publisher, settings)


@pytest.fixture
def history_too_old() -> HistoryTooOldError:
    return HistoryTooOldError(
        404, '{"error":{"code":404,"message":"Requested entity was not found."}}'
    )
