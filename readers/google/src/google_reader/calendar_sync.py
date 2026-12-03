"""Calendar sync and "starting soon" reminders, per mailbox.

One cron entry point, `run()`, every few minutes:

  1. For each in-scope mailbox, an incremental sync of its primary calendar
     from the stored syncToken. The very first sync of a mailbox is a full
     listing from *now* that seeds state and publishes one `baseline` per
     meeting not yet known, which only state-mirroring consumers (the graph)
     use; it announces no change. A 410 on
     the token is a full listing again, which publishes whatever differs from
     the stored snapshots — so a lapsed token loses nothing and repeats nothing.
  2. For each mailbox, the meetings starting within the lead time get one
     "starting soon" record each, guarded by a marker so the next run, and the
     next attendee's calendar, do not send it again.

Changes are published once per meeting, not once per attendee: every copy is
compared with one shared snapshot (`calendar_events`), so the first copy of a
move publishes and the rest find nothing to say. Concurrent copies can both
publish; the record's (key_hash, kind, version) is identical, and the consumer
keys on it.

The checkpoint — the syncToken — is only saved after everything read was
published, as with the Gmail history id: a failure re-reads, never skips.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import structlog

from . import calendar_events as ce
from . import metrics
from .config import Settings
from .gcalendar import CalendarClient, CalendarUnavailable, SyncTokenExpired
from .models import CalendarRecord

log = structlog.get_logger(__name__)


@dataclass
class CalendarResult:
    mailbox: str
    published: int = 0
    reminders: int = 0
    resynced: bool = False
    seeded: bool = False
    skipped: Counter = field(default_factory=Counter)
    error: str | None = None


class CalendarSync:
    def __init__(self, calendar: CalendarClient, store, publisher, state, settings: Settings):
        self.calendar = calendar
        self.store = store
        self.publisher = publisher
        self.state = state
        self.settings = settings

    # -- cron ---------------------------------------------------------------

    async def in_scope_mailboxes(self) -> list[str]:
        """The Gmail lane's active mailboxes, through the same scope gate."""
        out = []
        for m in await self.state.active_mailboxes():
            if not self.settings.is_out_of_scope(m.email, m.org_unit_path):
                out.append(m.email)
        return sorted(out)

    async def run(self) -> dict:
        mailboxes = await self.in_scope_mailboxes()
        sem = asyncio.Semaphore(self.settings.mailbox_concurrency)

        async def one(email: str) -> CalendarResult:
            async with sem:
                result = CalendarResult(mailbox=email)
                try:
                    result = await self.sync_mailbox(email)
                    result.reminders = await self.reminders(email)
                except CalendarUnavailable as exc:
                    log.warning("calendar unavailable", mailbox=email, status=exc.status)
                    metrics.emit(metrics.CALENDAR_UNAVAILABLE, mailbox=email)
                    result.error = "unavailable"
                except Exception as exc:  # noqa: BLE001
                    log.error("calendar sync failed", mailbox=email, error=type(exc).__name__)
                    metrics.emit(metrics.CALENDAR_SYNC_FAILED, mailbox=email)
                    result.error = type(exc).__name__
                return result

        # Sequential per mailbox, concurrent across them — like the sweep.
        results = await asyncio.gather(*(one(m) for m in mailboxes))
        skipped: Counter = Counter()
        for r in results:
            skipped.update(r.skipped)
        summary = {
            "mailboxes": len(mailboxes),
            "failed": sum(1 for r in results if r.error),
            "published": sum(r.published for r in results),
            "reminders": sum(r.reminders for r in results),
            "resynced": sum(1 for r in results if r.resynced),
            "seeded": sum(1 for r in results if r.seeded),
            "skipped": dict(skipped),
        }
        log.info("calendar run", **summary)
        return summary

    # -- sync ---------------------------------------------------------------

    async def sync_mailbox(self, email: str) -> CalendarResult:
        email = email.lower()
        if not await self._in_scope(email):
            # The scope gate stays ahead of every Calendar call, as for Gmail.
            return CalendarResult(mailbox=email, skipped=Counter({"out of scope": 1}))

        st = await self.store.get_mailbox(email)
        if st.sync_token:
            try:
                changes = await self.calendar.list_changes(email, sync_token=st.sync_token)
                return await self._apply(email, changes, seed=False, full=False)
            except SyncTokenExpired:
                log.info("calendar sync token expired, full sync", mailbox=email)
                metrics.emit(metrics.CALENDAR_RESYNC, mailbox=email)
                await self.store.record_resync(email)
                result = await self._full(email, seed=False)
                result.resynced = True
                return result
        return await self._full(email, seed=not st.seeded)

    async def _in_scope(self, email: str) -> bool:
        """The Gmail lane's scope gate, read fresh: an opt-out takes effect at once."""
        st_mail = await self.state.get(email.lower())
        return st_mail.status == "active" and not self.settings.is_out_of_scope(
            email.lower(), st_mail.org_unit_path
        )

    async def _full(self, email: str, *, seed: bool) -> CalendarResult:
        changes = await self.calendar.list_changes(email, time_min=datetime.now(UTC))
        result = await self._apply(email, changes, seed=seed, full=True)
        result.seeded = seed
        return result

    async def _apply(self, email: str, changes, *, seed: bool, full: bool) -> CalendarResult:
        records, writes, ids, skipped = await self._process(email, changes.items, seed=seed)
        if records:
            await self.publisher.publish_calendar(records)
            metrics.emit(metrics.CALENDAR_PUBLISHED, len(records), mailbox=email)
        for h, snap in writes.items():
            await self.store.put_snapshot(h, snap)
        await self.store.put_ical_uids(email, ids)
        for reason, n in skipped.items():
            metrics.emit(metrics.CALENDAR_SKIPPED, n, mailbox=email, reason=reason)
        # Saved last: a failure above leaves the old token, and the next run
        # reads the same changes again.
        await self.store.save_mailbox(email, sync_token=changes.next_sync_token, full_sync=full)
        return CalendarResult(mailbox=email, published=len(records), skipped=skipped)

    async def _snapshot(self, h: str, writes: dict[str, dict]) -> dict | None:
        if h in writes:
            return writes[h]
        return await self.store.get_snapshot(h)

    async def _process(
        self, email: str, items: list[dict], *, seed: bool
    ) -> tuple[list[CalendarRecord], dict[str, dict], dict[str, str], Counter]:
        s = self.settings
        now = datetime.now(UTC)
        domain = s.workspace_domain
        max_chars = s.calendar_max_description_chars

        # A cancellation carries little but its id: name its meeting from what
        # this mailbox saw before.
        known = {i["id"]: i["iCalUID"] for i in items if i.get("id") and i.get("iCalUID")}
        wanted = set()
        for i in items:
            if not i.get("iCalUID"):
                if i.get("id") and i["id"] not in known:
                    wanted.add(i["id"])
                if i.get("recurringEventId") and i["recurringEventId"] not in known:
                    wanted.add(i["recurringEventId"])
        known.update(await self.store.get_ical_uids(email, sorted(wanted)))

        records: list[CalendarRecord] = []
        writes: dict[str, dict] = {}
        ids: dict[str, str] = {}
        skipped: Counter = Counter()

        # The series before its occurrences, so an occurrence changed on its
        # own is compared with the series as it now stands.
        for item in sorted(items, key=ce.is_instance):
            ical = (
                item.get("iCalUID")
                or known.get(item.get("id") or "")
                or known.get(item.get("recurringEventId") or "")
            )
            if not ical:
                skipped["unknown"] += 1
                continue
            if item.get("id") and item.get("iCalUID"):
                ids[item["id"]] = item["iCalUID"]

            key = ce.meeting_key(ical, item)
            h = ce.key_hash(key)
            reason = ce.exclusion(item)
            if reason == "private":
                # Emptied: what was known of it is forgotten, including what was
                # kept of it after it ended. If it had been said, one
                # contentless `withdrawn` tells the subscribers to stop (the
                # graph's lane would otherwise keep writing a series'
                # occurrences); osnova-connector drops it.
                old = await self._snapshot(h, writes)
                kept = await self._snapshot(ce.past_key(h), writes)
                if await self._was_said(old, item, ical, writes) or (
                    kept is not None and not kept.get("private")
                ):
                    records.append(ce.withdrawn_record(item, key, ical, email))
                writes[h] = ce.private_snapshot(old, email)
                if kept is not None:
                    writes[ce.past_key(h)] = ce.private_snapshot(kept, email)
                skipped["private"] += 1
                continue
            if reason:
                skipped[reason] += 1
                continue

            old = await self._snapshot(h, writes)
            revealed = False
            if old and old.get("private"):
                hidden = ce.still_private(old, email)
                if hidden is not None:
                    if hidden != old:
                        writes[h] = hidden
                    skipped["private"] += 1
                    continue
                # Every mailbox that hid it now shows it: it is new again, and
                # is announced (or, on a first sync, recorded) like one.
                old, revealed = None, True
            series = None
            if ce.is_instance(item):
                # Checked whether or not the occurrence has a snapshot of its
                # own: one published before its series went private (or a
                # cancelled exception, which carries no visibility at all) is
                # private now too.
                series = await self._snapshot(ce.key_hash(ical), writes)
                if series and series.get("private"):
                    skipped["private"] += 1
                    continue
            if seed and old is not None:
                # Already known, from another mailbox that is synced live. Its
                # incremental sync announces any change against this snapshot;
                # overwriting it here, silently, would swallow that change.
                continue
            baseline = old
            if baseline is None and series is not None and not revealed:
                baseline = ce.instance_baseline(series, item)

            if item.get("status") == ce.CANCELLED:
                if baseline is None:
                    # Never seen, so never said: nothing to take back.
                    skipped["unknown cancelled"] += 1
                    continue
                new = ce.cancelled_snapshot(baseline)
            else:
                new = ce.snapshot(item, domain, max_chars)

            # A meeting already over is still a fact the graph mirrors,
            # so its changes are published, marked `past`. Its
            # snapshot goes beside the live one rather than over it: the live
            # one is the baseline Mind's diffs keep using.
            past = ce.ends_before(new, now)
            target = h
            if past:
                target = ce.past_key(h)
                prior = await self._snapshot(target, writes)
                if prior is not None and prior.get("private"):
                    # Kept after it ended, then hidden: same rule as the live one.
                    hidden = ce.still_private(prior, email)
                    if hidden is not None:
                        if hidden != prior:
                            writes[target] = hidden
                        skipped["private"] += 1
                        continue
                    prior = None
                if prior is not None:
                    baseline = prior

            if seed:
                # The first sync announces nothing new, but says once what is
                # already on the calendar, so a subscriber that mirrors state
                # (the graph) starts from it. `baseline` is not a change, and
                # osnova-connector drops it.
                fresh = old is None and new.get("status") != ce.CANCELLED and not past
                kinds = ["baseline"] if fresh else []
            else:
                kinds = ce.diff(baseline, new)
            for kind in kinds:
                records.append(
                    ce.record(
                        kind=kind,
                        item=item,
                        key=key,
                        ical_uid=ical,
                        old=baseline,
                        new=new,
                        mailbox=email,
                        domain=domain,
                        max_chars=max_chars,
                        past=past,
                    )
                )
            writes[target] = new
        return records, writes, ids, skipped

    async def _was_said(self, old: dict | None, item: dict, ical: str, writes) -> bool:
        """Whether a meeting now private was announced before it hid.

        Its own snapshot says so; an occurrence without one was announced as
        part of its series, unless the series is gone or hidden itself.
        """
        if old is not None:
            return not old.get("private")
        if not ce.is_instance(item):
            return False
        series = await self._snapshot(ce.key_hash(ical), writes)
        return bool(series) and not series.get("private") and (
            series.get("status") != ce.CANCELLED
        )

    # -- starting soon ------------------------------------------------------

    async def reminders(self, email: str) -> int:
        """One "starting soon" per meeting about to start. Idempotent by marker."""
        s = self.settings
        if not await self._in_scope(email):
            return 0
        now = datetime.now(UTC)
        lead = timedelta(
            minutes=s.calendar_reminder_lead_minutes + s.calendar_cron_interval_minutes
        )
        items = await self.calendar.upcoming_instances(
            email, time_min=now, time_max=now + lead
        )
        out: list[tuple[str, CalendarRecord]] = []
        for item in items:
            if item.get("status") == ce.CANCELLED or ce.exclusion(item):
                continue
            if ce.reminder_wanted(item, s.workspace_domain):
                continue
            start = ce.parse_time(item.get("start"))
            if start is None or not ce.within(now, start, lead):
                continue
            ical = item.get("iCalUID")
            if not ical:
                continue
            key = ce.meeting_key(ical, item)
            h = ce.key_hash(key)
            # A meeting private anywhere is private here too.
            if any(
                (snap or {}).get("private")
                for snap in (
                    await self.store.get_snapshot(h),
                    await self.store.get_snapshot(ce.key_hash(ical)),
                )
            ):
                continue
            marker = f"{h}-{ce.compact(item.get('start'))}"
            if await self.store.reminded(marker):
                continue
            new = ce.snapshot(item, s.workspace_domain, s.calendar_max_description_chars)
            out.append(
                (
                    marker,
                    ce.record(
                        kind="starting_soon",
                        item=item,
                        key=key,
                        ical_uid=ical,
                        old=None,
                        new=new,
                        mailbox=email,
                        domain=s.workspace_domain,
                        max_chars=s.calendar_max_description_chars,
                    ),
                )
            )
        if not out:
            return 0
        await self.publisher.publish_calendar([r for _, r in out])
        # Marked after the publish: a failed publish is retried next run, and a
        # second copy published meanwhile carries the same id.
        for marker, _ in out:
            await self.store.mark_reminded(marker)
        metrics.emit(metrics.CALENDAR_REMINDERS, len(out), mailbox=email)
        return len(out)
