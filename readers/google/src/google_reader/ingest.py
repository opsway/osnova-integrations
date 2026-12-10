"""Mailbox sync: incremental delta, plus the two recovery paths.

Three entry points:

    sync_mailbox()      normal path. history delta from the stored checkpoint,
                        automatically falling back to reconcile() on 404.
    reconcile()         bounded newest-first rescan. Used when the change log
                        no longer reaches our checkpoint.
    initial_backfill()  first load for a newly discovered mailbox.

Two design decisions worth not undoing:

1. reconcile() reads the mailbox's current historyId *before* it lists any
   messages. If the anchor were captured afterwards, mail arriving during the
   rescan would be in neither the listing nor the next delta — a permanent,
   silent gap. Capturing first means the worst case is re-processing a few
   messages, and the enricher is idempotent.

2. The delta path advances the checkpoint even when nothing changed. This is
   what stops quiet mailboxes from ageing out of Gmail's change-log window.
   Low-traffic mailboxes are the ones that go stale, not busy ones, precisely
   because nothing ever moves their checkpoint forward.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog

from . import bodies, metrics, participants, threads
from . import embed as embedmod
from .config import Settings
from .gmail import (
    GmailClient,
    HistoryTooOldError,
    MailboxUnavailableError,
)
from .models import MessageRecord, ThreadMessage
from .publisher import Publisher
from .state import MailboxState, StateStore

log = structlog.get_logger(__name__)

# Re-scan a little before the last known message so a boundary message that
# arrived mid-sync cannot fall through the crack between runs.
# Gmail's messages.list excludes SPAM and TRASH by default and drafts by nothing,
# so a draft arrives here looking like mail. It is not: it was never sent, it has
# no recipients until it does, and Gmail mints a **new Message-ID on every
# autosave** — so one draft typed over twenty seconds became five Email nodes in
# five separate threads, its subject growing a word at a time. The thread key is
# derived from References, which a draft has none of, so each save also became
# its own conversation.
#
# Skipped rather than mirrored-and-labelled: an unsent message is not a fact
# about the world, and the graph's job is what happened.
DRAFT_LABEL = "DRAFT"

# User labels' ids are Gmail's "Label_<n>", per mailbox; system labels are
# their own names.
USER_LABEL_PREFIX = "Label_"
# How long a mailbox's id -> name map is trusted. A label renamed within it is
# published under its old name until then; one made within it is fetched at once.
LABELS_TTL = 600.0

RECONCILE_OVERLAP = timedelta(days=2)

# Hard stop so a misconfigured floor cannot walk an entire mailbox.
MAX_RECONCILE_PAGES = 200

# When a whole page contains only ids we already have, we are back in
# already-synced territory. Two in a row is enough to stop.
ALL_KNOWN_PAGES_TO_STOP = 2


@dataclass
class SyncResult:
    mailbox: str
    ingested: int = 0
    resynced: bool = False
    skipped: str | None = None

    def __str__(self) -> str:
        if self.skipped:
            return f"{self.mailbox}: skipped ({self.skipped})"
        tail = " [resync]" if self.resynced else ""
        return f"{self.mailbox}: +{self.ingested}{tail}"


class Ingestor:
    def __init__(
        self,
        gmail: GmailClient,
        state: StateStore,
        publisher: Publisher,
        settings: Settings,
        embedder: embedmod.Embedder | None = None,
    ) -> None:
        self.gmail = gmail
        self.state = state
        self.publisher = publisher
        self.settings = settings
        self.embedder = embedder
        # mailbox -> (fetched at, label id -> name).
        self._labels: dict[str, tuple[float, dict[str, str]]] = {}

    # -- top level --------------------------------------------------------

    async def sync_mailbox(self, email: str) -> SyncResult:
        st = await self.state.get(email)

        if st.status == "excluded":
            return SyncResult(mailbox=email, skipped="excluded OU")
        if st.status in ("suspended", "unavailable"):
            return SyncResult(mailbox=email, skipped=st.status)
        # Scope gate. Must stay ahead of every Gmail call — this application is
        # the only thing enforcing scope now that DWD grants domain-wide access.
        if self.settings.is_out_of_scope(email, st.org_unit_path):
            if not self.settings.is_monitored(email):
                reason = "not on allowlist"
            elif self.settings.is_excluded_mailbox(email):
                reason = "excluded mailbox"
            else:
                reason = "excluded OU"
            await self.state.mark_status(email, "excluded")
            return SyncResult(mailbox=email, skipped=reason)

        if st.needs_backfill:
            return await self.initial_backfill(email)

        try:
            return await self._delta(email, st)
        except HistoryTooOldError:
            # Expected condition, not an incident. Any outage longer than
            # Gmail's change-log window produces this for some mailboxes.
            log.info("history checkpoint aged out, reconciling", mailbox=email)
            metrics.emit(metrics.RESYNC, mailbox=email, reason="history_404")
            await self.state.record_resync(email)
            result = await self.reconcile(email, st)
            result.resynced = True
            return result
        except MailboxUnavailableError as exc:
            # Suspended user, unlicensed account, or a Google Group — Groups
            # have no impersonable mailbox at all.
            log.warning("mailbox unavailable", mailbox=email, detail=exc.body[:200])
            metrics.emit(metrics.MAILBOX_UNAVAILABLE, mailbox=email)
            await self.state.mark_status(email, "unavailable")
            return SyncResult(mailbox=email, skipped="unavailable")

    # -- incremental ------------------------------------------------------

    async def _delta(self, email: str, st: MailboxState) -> SyncResult:
        assert st.history_id is not None

        added_ids: list[str] = []
        page_token: str | None = None
        latest_history_id: str | None = None

        while True:
            page = await self.gmail.history(
                email, st.history_id, page_token=page_token
            )
            added_ids.extend(m["id"] for m in page.added)
            if page.history_id:
                latest_history_id = page.history_id
            page_token = page.next_page_token
            if not page_token:
                break

        # De-dup within the batch: a message touched several times shows up
        # once per history entry.
        added_ids = list(dict.fromkeys(added_ids))

        records, excluded = await self._fetch_metadata(email, added_ids)

        if records:
            await self.publisher.publish_messages(records)
            metrics.emit(metrics.MESSAGES_INGESTED, len(records), mailbox=email)

        # Advance even on an empty delta — see module docstring, point 2.
        checkpoint = latest_history_id or st.history_id
        await self.state.save_checkpoint(
            email,
            history_id=checkpoint,
            newest_internal_date=_newest_date(records),
            new_ids=[r.gmail_id for r in records] + excluded,
        )

        return SyncResult(mailbox=email, ingested=len(records))

    # -- recovery ---------------------------------------------------------

    async def reconcile(
        self, email: str, st: MailboxState | None = None, *, full: bool = False
    ) -> SyncResult:
        """Bounded newest-first rescan.

        The gmail.metadata scope forbids the `q` parameter, so this cannot ask
        Gmail for "messages after date X". Instead it walks the id list, which
        Gmail returns newest-first, skipping ids already in `recent_ids` and
        stopping once it has walked past the floor.
        """
        st = st or await self.state.get(email)

        # (1) Anchor BEFORE listing. Order matters — see module docstring.
        profile = await self.gmail.get_profile(email)
        anchor = profile["historyId"]

        floor = self._floor(st, full=full)
        known = set(st.recent_ids)

        page_token: str | None = None
        pages = 0
        all_known_streak = 0
        total_ingested = 0
        newest_seen: datetime | None = None
        fresh_ids: list[str] = []

        # With gmail.readonly the `q` parameter is available, so the floor can
        # bound the *listing* rather than only the publishing. Under
        # gmail.metadata `q` is forbidden and the client drops it, falling back
        # to the id-diff walk below.
        search_q: str | None = None
        if floor is not None and self.settings.supports_search_query:
            search_q = f"after:{floor.strftime('%Y/%m/%d')}"

        while pages < MAX_RECONCILE_PAGES:
            ids, page_token = await self.gmail.list_message_ids(
                email, page_token=page_token, q=search_q
            )
            pages += 1
            if not ids:
                break

            unknown = [i for i in ids if i not in known]

            if not unknown:
                all_known_streak += 1
                if all_known_streak >= ALL_KNOWN_PAGES_TO_STOP:
                    log.debug("reconcile caught up", mailbox=email, pages=pages)
                    break
                if not page_token:
                    break
                continue
            all_known_streak = 0

            records, excluded = await self._fetch_metadata(email, unknown)
            # Settled, so the next reconcile does not fetch them again.
            fresh_ids.extend(excluded)
            if records:
                # Only publish what is at or above the floor.
                in_window = [
                    r for r in records if r.sent_at is None or floor is None or r.sent_at >= floor
                ]
                if in_window:
                    await self.publisher.publish_messages(in_window)
                    metrics.emit(
                        metrics.MESSAGES_INGESTED, len(in_window), mailbox=email, mode="reconcile"
                    )
                    total_ingested += len(in_window)
                    fresh_ids.extend(r.gmail_id for r in in_window)

                batch_newest = _newest_date(records)
                if batch_newest and (newest_seen is None or batch_newest > newest_seen):
                    newest_seen = batch_newest

                # Newest-first ordering: once the oldest message on this page
                # is below the floor, everything after it is too.
                oldest = min(
                    (r.sent_at for r in records if r.sent_at is not None),
                    default=None,
                )
                if floor is not None and oldest is not None and oldest < floor:
                    break

            if not page_token:
                break

        # (4) Checkpoint to the anchor captured in step 1, not to "now".
        await self.state.save_checkpoint(
            email,
            history_id=anchor,
            newest_internal_date=newest_seen,
            new_ids=fresh_ids,
            full_sync=full,
        )

        log.info(
            "reconcile complete",
            mailbox=email,
            ingested=total_ingested,
            pages=pages,
            floor=floor.isoformat() if floor else None,
        )
        return SyncResult(mailbox=email, ingested=total_ingested)

    async def initial_backfill(self, email: str) -> SyncResult:
        """First load for a newly discovered mailbox.

        With initial_backfill_days == 0 this is forward-only: it anchors on the
        mailbox's current historyId and publishes nothing. Historical mail is
        never listed, never fetched, never seen — which is a stronger statement
        than "we fetched it and filtered it out", and the one the DPIA makes.
        """
        if self.settings.initial_backfill_days <= 0:
            profile = await self.gmail.get_profile(email)
            await self.state.save_checkpoint(
                email, history_id=profile["historyId"], full_sync=True
            )
            log.info(
                "forward-only anchor set; no historical mail read",
                mailbox=email,
                history_id=profile["historyId"],
            )
            return SyncResult(mailbox=email, skipped="forward-only anchor")

        log.info("initial backfill", mailbox=email, days=self.settings.initial_backfill_days)
        return await self.reconcile(email, full=True)

    def _floor(self, st: MailboxState, *, full: bool) -> datetime | None:
        now = datetime.now(UTC)
        if full:
            return now - timedelta(days=self.settings.initial_backfill_days)

        hard_limit = now - timedelta(days=self.settings.reconcile_lookback_days)
        if st.last_internal_date is None:
            return hard_limit
        # Overlap backwards from the last known message, but never scan
        # further back than the configured lookback.
        return max(st.last_internal_date - RECONCILE_OVERLAP, hard_limit)

    # -- helpers ----------------------------------------------------------

    async def _fetch_metadata(
        self, email: str, ids: list[str]
    ) -> tuple[list[MessageRecord], list[str]]:
        """Fetch metadata for ids, concurrency-capped inside GmailClient: the records to
        publish, and the ids excluded for a participant (never published, never refetched)."""
        if not ids:
            return [], []
        excluded: list[str] = []

        async def one(mid: str) -> MessageRecord | None:
            try:
                raw = await self.gmail.get_message(email, mid)
                if DRAFT_LABEL in (raw.get("labelIds") or []):
                    # Before the body and before the thread-context call, which
                    # is a second request. See the constant for why at all.
                    metrics.emit(metrics.MESSAGES_SKIPPED, mailbox=email, reason="draft")
                    return None
                thread = await self._thread(email, raw)
                if participants.excluded(
                    [raw, *((thread or {}).get("messages") or [])],
                    self.settings.excluded_participants,
                ):
                    metrics.emit(
                        metrics.MESSAGES_SKIPPED, mailbox=email, reason="excluded participant"
                    )
                    excluded.append(mid)
                    return None
                body = None
                if self.settings.include_bodies:
                    body = bodies.extract(
                        raw.get("payload") or {},
                        max_chars=self.settings.max_body_chars,
                        strip_quotes=self.settings.strip_quoted_replies,
                    )
                context, context_truncated = self._thread_context(email, raw, thread)
                # A failure here fails the message, which the next reconcile
                # retries: a record never goes out without its label names, or a
                # consumer would miss a Private label.
                names = await self._label_names(email, raw.get("labelIds") or [])
                return MessageRecord.from_gmail(
                    raw,
                    mailbox=email,
                    domain=self.settings.workspace_domain,
                    body=body,
                    thread_context=context,
                    thread_context_truncated=context_truncated,
                    label_names=names,
                )
            except MailboxUnavailableError:
                raise
            except Exception as exc:  # noqa: BLE001
                # One unreadable message must not sink the batch; the next
                # reconcile will retry it since it never enters recent_ids.
                log.warning("metadata fetch failed", mailbox=email, gmail_id=mid, error=str(exc))
                metrics.emit(metrics.SYNC_FAILED, mailbox=email, gmail_id=mid)
                return None

        results = await asyncio.gather(*(one(i) for i in ids))
        records = [r for r in results if r is not None]
        await self._embed(email, records)
        return records, excluded

    async def _label_names(self, email: str, ids: list[str]) -> list[str]:
        """label_ids by name, in order.

        System labels (INBOX, SENT, CATEGORY_*) are their own names and cost no
        call. A user label is resolved from the mailbox's labels.list, cached for
        LABELS_TTL; a label not in the cache (made since) refreshes it once.
        """
        if not any(i.startswith(USER_LABEL_PREFIX) for i in ids):
            return list(ids)
        now = time.monotonic()
        cached = self._labels.get(email)
        if cached is None or now - cached[0] > LABELS_TTL or any(
            i.startswith(USER_LABEL_PREFIX) and i not in cached[1] for i in ids
        ):
            cached = (now, await self.gmail.list_labels(email))
            self._labels[email] = cached
        return [cached[1].get(i, i) for i in ids]

    async def _embed(self, email: str, records: list[MessageRecord]) -> None:
        """Attach one vector per record, in place.

        Batched across the whole delta rather than per message, because Vertex
        charges and rate-limits per request: a 20-message delta is one or two
        requests instead of twenty.

        Failure must never cost a message. An unembedded record is unsearchable,
        which is recoverable by a re-embed; a dropped record is not recoverable
        at all, because the body exists nowhere else once the Pub/Sub window
        closes. So this swallows everything and counts it.
        """
        if not records or self.embedder is None or not self.embedder.enabled:
            return

        docs: list[str] = []
        cuts: list[bool] = []
        for r in records:
            doc, cut = embedmod.fit(
                embedmod.message_document(r.subject, r.body_text)
            )
            docs.append(doc)
            cuts.append(cut)

        try:
            vectors = await self.embedder.encode(docs)
        except Exception as exc:  # noqa: BLE001
            log.warning("embedding failed", mailbox=email, count=len(records),
                        error=str(exc))
            metrics.emit(metrics.EMBED_FAILED, len(records), mailbox=email)
            return

        truncated = 0
        for i, r in enumerate(records):
            r.vec_model = self.embedder.model
            r.vec_dims = embedmod.INDEX_DIMS
            if vectors[i]:
                r.vec = embedmod.truncate(vectors[i])
                r.vec_text_hash = embedmod.text_hash(docs[i])
                r.vec_truncated = cuts[i]
            if r.vec_truncated:
                truncated += 1
        if truncated:
            metrics.emit(metrics.EMBED_TRUNCATED, truncated, mailbox=email)

    async def _thread(self, email: str, raw: dict) -> dict | None:
        """The thread of a reply, when thread context or the participant exclusion needs it.

        Skipped entirely for a message that starts a thread: with no
        In-Reply-To and no References there is nothing earlier to fetch, and
        most mail is in that category. That check is what keeps this from
        doubling the API calls for the whole pipeline — and, more importantly,
        it means a standalone message never triggers a read of anything older
        than itself.

        With context off but exclusions set, only the thread's headers are read
        (format=metadata). A failure must not lose the message when the thread
        is only context: it degrades to none and is counted. With exclusions set
        it raises instead, so the message is not published unchecked and the
        next reconcile retries it.
        """
        guarded = bool(self.settings.excluded_participants)
        if not (self.settings.thread_context_enabled or guarded):
            return None

        headers = {
            (h.get("name") or "").lower(): (h.get("value") or "")
            for h in (raw.get("payload") or {}).get("headers") or []
        }
        if not (headers.get("in-reply-to") or headers.get("references")):
            return None

        thread_id = raw.get("threadId")
        if not thread_id:
            return None

        try:
            if self.settings.thread_context_enabled:
                return await self.gmail.get_thread(email, thread_id)
            return await self.gmail.get_thread_headers(
                email, thread_id, participants.PARTICIPANT_HEADERS
            )
        except MailboxUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001
            if guarded:
                raise
            log.warning(
                "thread context fetch failed",
                mailbox=email,
                gmail_id=raw.get("id"),
                thread_id=thread_id,
                error=str(exc),
            )
            metrics.emit(metrics.THREAD_CONTEXT_FAILED, mailbox=email)
            return None

    def _thread_context(
        self, email: str, raw: dict, thread: dict | None
    ) -> tuple[list[ThreadMessage], bool]:
        """The thread's prior messages, assembled within the context budget."""
        if thread is None or not self.settings.thread_context_enabled:
            return [], False
        context, truncated = threads.build_context(
            thread,
            current_gmail_id=raw["id"],
            domain=self.settings.workspace_domain,
            max_total_chars=self.settings.max_thread_context_chars,
            max_message_chars=self.settings.max_thread_message_chars,
            strip_quotes=self.settings.strip_quoted_replies,
        )
        if truncated:
            metrics.emit(metrics.THREAD_CONTEXT_TRUNCATED, mailbox=email)
        return context, truncated


def _newest_date(records: list[MessageRecord]) -> datetime | None:
    dates = [r.sent_at for r in records if r.sent_at is not None]
    return max(dates) if dates else None
