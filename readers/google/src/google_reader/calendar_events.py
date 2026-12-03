"""What a calendar event is, whether it may leave, and what changed.

Pure functions, no I/O: `calendar_sync` does the reading and the bookkeeping.

**Selection.** Every event on the primary calendar is a candidate — meetings
with others and solo blocks alike — except two kinds that never leave:

  * visibility `private` or `confidential`: the owner said "not for others",
    and this is the owner's own word, not an inference;
  * eventType `outOfOffice`, `focusTime`, `workingLocation`: somebody's
    availability, not a meeting.

A meeting seen as private in *any* mailbox stays private while any mailbox that
saw it so still does (the snapshot remembers which): one attendee's copy cannot
make public what another's hid. One announced before it hid is `withdrawn`.

**Identity.** The same meeting is on every attendee's calendar with a different
event id, so the key is the iCalUID — identical everywhere, like an email's
Message-ID — and, for one occurrence of a series changed on its own, the
iCalUID plus that occurrence's original start.

**Change.** A change is a difference between two snapshots of the same meeting:
the one last published (shared by all mailboxes) and the one just read. So the
second, third and eighth attendee's copy of the same move find the snapshot
already moved and publish nothing.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta

from . import bodies
from .models import CalendarAttendee, CalendarRecord, EventTime

PRIVATE_VISIBILITY = frozenset({"private", "confidential"})
EXCLUDED_EVENT_TYPES = frozenset({"outOfOffice", "focusTime", "workingLocation"})
CANCELLED = "cancelled"


# -- selection ---------------------------------------------------------------


def is_private(item: dict) -> bool:
    return (item.get("visibility") or "default") in PRIVATE_VISIBILITY


def exclusion(item: dict) -> str | None:
    """Why this event must never be published, or None."""
    if is_private(item):
        return "private"
    event_type = item.get("eventType") or "default"
    if event_type in EXCLUDED_EVENT_TYPES:
        return event_type
    return None


# -- time --------------------------------------------------------------------


def parse_time(t: dict | None) -> datetime | None:
    """A Calendar time as an aware UTC datetime. All-day dates are midnight UTC."""
    if not t:
        return None
    if t.get("dateTime"):
        dt = datetime.fromisoformat(t["dateTime"].replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)
    if t.get("date"):
        d = date.fromisoformat(t["date"])
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    return None


def canonical(t: dict | None) -> str | None:
    """One string per instant, whichever zone it was written in."""
    if not t:
        return None
    if t.get("date") and not t.get("dateTime"):
        return t["date"]
    dt = parse_time(t)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def compact(t: dict | None) -> str:
    """`20261104T130000Z` / `20261104`: a time fit for an id."""
    c = canonical(t) or "none"
    return c.replace("-", "").replace(":", "")


def event_time(t: dict | None) -> EventTime | None:
    if not t:
        return None
    return EventTime(
        date_time=t.get("dateTime"), date=t.get("date"), time_zone=t.get("timeZone")
    )


def _shift(series_start: dict, series_end: dict, original: dict) -> dict | None:
    """The end an occurrence starting at `original` has, by the series' duration."""
    s, e, o = parse_time(series_start), parse_time(series_end), parse_time(original)
    if not (s and e and o):
        return None
    end = o + (e - s)
    if original.get("date") and not original.get("dateTime"):
        return {"date": end.date().isoformat()}
    return {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "timeZone": original.get("timeZone")}


# -- identity ----------------------------------------------------------------


def digest(value: object, n: int = 16) -> str:
    raw = json.dumps(value, sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:n]


def key_hash(key: str) -> str:
    """The id-safe form of a meeting key: iCalUIDs carry '@', ':' and worse."""
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def is_instance(item: dict) -> bool:
    return bool(item.get("recurringEventId") and item.get("originalStartTime"))


def meeting_key(ical_uid: str, item: dict) -> str:
    if is_instance(item):
        return f"{ical_uid}@{canonical(item['originalStartTime'])}"
    return ical_uid


# -- snapshot and diff -------------------------------------------------------


def _attendee(a: dict, domain: str) -> CalendarAttendee:
    email = (a.get("email") or "").strip().lower()
    return CalendarAttendee(
        email=email,
        name=a.get("displayName") or None,
        response=a.get("responseStatus"),
        optional=bool(a.get("optional")),
        organizer=bool(a.get("organizer")),
        internal=email.endswith("@" + domain.lower()),
    )


def people(item: dict, domain: str) -> tuple[list[CalendarAttendee], list[str]]:
    """Attendees (people) and rooms (resources), apart."""
    attendees: list[CalendarAttendee] = []
    rooms: list[str] = []
    for a in item.get("attendees") or []:
        if not a.get("email"):
            continue
        if a.get("resource"):
            rooms.append(a.get("displayName") or a["email"])
            continue
        attendees.append(_attendee(a, domain))
    return attendees, rooms


def conference_link(item: dict) -> str | None:
    if item.get("hangoutLink"):
        return item["hangoutLink"]
    for ep in (item.get("conferenceData") or {}).get("entryPoints") or []:
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            return ep["uri"]
    return None


def description_text(item: dict, max_chars: int) -> tuple[str | None, bool]:
    raw = item.get("description") or ""
    if not raw.strip():
        return None, False
    text = bodies.html_to_text(raw) if "<" in raw else raw
    text = bodies.normalise(text)
    if len(text) > max_chars:
        return text[:max_chars], True
    return text or None, False


def snapshot(item: dict, domain: str, max_chars: int) -> dict:
    """What is compared and remembered about a meeting. Plain data, for Firestore.

    Holds enough to describe the meeting when it is cancelled (a cancelled
    event in an incremental sync carries little but its id) and to be the
    baseline of an occurrence changed on its own. Not the description: only
    its digest.
    """
    attendees, rooms = people(item, domain)
    desc, _ = description_text(item, max_chars)
    org = item.get("organizer") or {}
    return {
        "status": item.get("status") or "confirmed",
        "title": item.get("summary"),
        "start": item.get("start"),
        "end": item.get("end"),
        "recurrence": list(item.get("recurrence") or []),
        "attendees": [a.model_dump() for a in attendees],
        "rooms": rooms,
        "organizer": {"email": (org.get("email") or "").lower(), "name": org.get("displayName")}
        if org.get("email")
        else None,
        "location": item.get("location"),
        "conference_link": conference_link(item),
        "description_hash": digest(desc) if desc else None,
        "private": False,
    }


def cancelled_snapshot(old: dict | None) -> dict:
    """A cancellation keeps what was known, so the record can still say what it was."""
    snap = dict(old or {})
    snap["status"] = CANCELLED
    snap.setdefault("private", False)
    return snap


def private_snapshot(old: dict | None, mailbox: str) -> dict:
    """What is kept of a meeting once a mailbox shows it private: who hid it, nothing else.

    `by` lists the mailboxes whose copy is private. A snapshot marked private
    without `by` is private for good.
    """
    if old and old.get("private") and "by" not in old:
        return old
    by = set(old.get("by") or []) if old and old.get("private") else set()
    return {"private": True, "by": sorted(by | {mailbox.lower()})}


def still_private(old: dict, mailbox: str) -> dict | None:
    """The private snapshot once `mailbox` shows the meeting again, or None when
    no mailbox hides it any more. One attendee's copy never reveals what another's hid."""
    if "by" not in old:
        return old
    by = set(old.get("by") or []) - {mailbox.lower()}
    return {"private": True, "by": sorted(by)} if by else None


def instance_baseline(series: dict | None, item: dict) -> dict | None:
    """What an occurrence was before it was changed on its own: the series, at its slot."""
    if not series or series.get("status") == CANCELLED or not is_instance(item):
        return None
    original = item["originalStartTime"]
    end = _shift(series.get("start") or {}, series.get("end") or {}, original)
    base = dict(series)
    base.update({"start": original, "end": end, "recurrence": []})
    return base


def attendee_emails(snap: dict) -> list[str]:
    return sorted({a["email"] for a in snap.get("attendees") or [] if a.get("email")})


def responses(snap: dict) -> list[tuple[str, str]]:
    """Who said what: `(address, responseStatus)`, sorted."""
    said = snap.get("attendees") or []
    return sorted({(a["email"], a.get("response") or "") for a in said if a.get("email")})


def organizer_email(snap: dict) -> str:
    return ((snap.get("organizer") or {}).get("email") or "").lower()


def _when(snap: dict) -> tuple:
    return (
        canonical(snap.get("start")),
        canonical(snap.get("end")),
        tuple(snap.get("recurrence") or []),
    )


def diff(old: dict | None, new: dict) -> list[str]:
    """The kinds of change from `old` to `new`; [] when no fact changed.

    Every fact a consumer mirrors is a kind: the first five are
    what Mind reacts to; `retitled`, `responses` (an RSVP, the address set
    unchanged) and `organizer` are for the graph, and osnova-connector drops
    them. Not a change: a colour, a reminder setting.
    """
    if old is None:
        return [] if new.get("status") == CANCELLED else ["created"]
    if new.get("status") == CANCELLED:
        return [] if old.get("status") == CANCELLED else ["cancelled"]
    if old.get("status") == CANCELLED:
        return ["created"]
    kinds: list[str] = []
    if _when(old) != _when(new):
        kinds.append("moved")
    if attendee_emails(old) != attendee_emails(new):
        kinds.append("attendees")
    if old.get("description_hash") != new.get("description_hash"):
        kinds.append("description")
    if (old.get("title") or "") != (new.get("title") or ""):
        kinds.append("retitled")
    if "attendees" not in kinds and responses(old) != responses(new):
        kinds.append("responses")
    if organizer_email(old) != organizer_email(new):
        kinds.append("organizer")
    return kinds


def version(kind: str, old: dict | None, new: dict) -> str:
    """What makes this change unique, so a re-publish of it collapses downstream."""
    if kind == "created":
        return "created" if old is None else f"restored-{compact(new.get('start'))}"
    if kind == "cancelled":
        return "cancelled"
    if kind == "moved":
        return f"{compact(new.get('start'))}-{digest(_when(new), 6)}"
    if kind == "attendees":
        return digest(attendee_emails(new), 12)
    if kind == "description":
        return new.get("description_hash") or "none"
    if kind == "starting_soon":
        return compact(new.get("start"))
    if kind == "retitled":
        return digest(new.get("title") or "", 12)
    if kind == "responses":
        return digest(responses(new), 12)
    if kind == "organizer":
        return digest(organizer_email(new), 12)
    if kind == "baseline":
        return "baseline"
    if kind == "withdrawn":
        return "withdrawn"
    raise ValueError(kind)


# -- the record --------------------------------------------------------------


PAST_SUFFIX = "-past"


def past_key(key_hash_: str) -> str:
    """Where a meeting's snapshot goes once it has ended.

    Kept apart from the live snapshot so a change read after a meeting ended
    leaves the baseline Mind's diffs use exactly as it was before past changes
    were published: the connector drops `past` records, and the
    next live change is compared with what was live.
    """
    return key_hash_ + PAST_SUFFIX


def ends_before(snap: dict, moment: datetime) -> bool:
    """True when a one-off meeting or an occurrence is already over."""
    if snap.get("recurrence"):
        return False
    end = parse_time(snap.get("end")) or parse_time(snap.get("start"))
    return end is not None and end < moment


def record(
    *,
    kind: str,
    item: dict,
    key: str,
    ical_uid: str,
    old: dict | None,
    new: dict,
    mailbox: str,
    domain: str,
    max_chars: int,
    past: bool = False,
) -> CalendarRecord:
    """A CalendarRecord for one kind of change. Cancellations describe the snapshot."""
    live = new.get("status") != CANCELLED
    if live:
        attendees, rooms = people(item, domain)
        desc, cut = description_text(item, max_chars)
        org = item.get("organizer") or {}
        organizer = (
            _attendee({**org, "organizer": True}, domain) if org.get("email") else None
        )
    else:
        attendees = [CalendarAttendee(**a) for a in new.get("attendees") or []]
        rooms = list(new.get("rooms") or [])
        desc, cut = None, False
        org = new.get("organizer") or {}
        organizer = (
            CalendarAttendee(
                email=org["email"],
                name=org.get("name"),
                organizer=True,
                internal=org["email"].endswith("@" + domain.lower()),
            )
            if org.get("email")
            else None
        )

    added: list[str] = []
    removed: list[str] = []
    if kind == "attendees" and old is not None:
        before, after = set(attendee_emails(old)), set(attendee_emails(new))
        added, removed = sorted(after - before), sorted(before - after)

    updated = _updated(item)

    start = new.get("start")
    return CalendarRecord(
        kind=kind,
        version=version(kind, old, new),
        key=key,
        key_hash=key_hash(key),
        ical_uid=ical_uid,
        series_hash=key_hash(ical_uid),
        recurring=bool(new.get("recurrence") or item.get("recurringEventId")),
        recurrence=list(new.get("recurrence") or []),
        original_start=event_time(item.get("originalStartTime")),
        recurring_event_id=item.get("recurringEventId"),
        mailbox=mailbox.lower(),
        event_id=item.get("id") or "",
        html_link=item.get("htmlLink"),
        status=new.get("status") or "confirmed",
        title=new.get("title"),
        start=event_time(start),
        end=event_time(new.get("end")),
        all_day=bool(start and start.get("date") and not start.get("dateTime")),
        previous_start=event_time(old.get("start")) if kind == "moved" and old else None,
        previous_end=event_time(old.get("end")) if kind == "moved" and old else None,
        organizer=organizer,
        attendees=attendees,
        attendees_added=added,
        attendees_removed=removed,
        rooms=rooms,
        location=new.get("location"),
        conference_link=new.get("conference_link"),
        description=desc,
        description_truncated=cut,
        visibility=item.get("visibility"),
        event_type=item.get("eventType"),
        updated=updated,
        past=past,
    )


def withdrawn_record(item: dict, key: str, ical_uid: str, mailbox: str) -> CalendarRecord:
    """A meeting that was announced is now private: say so, and nothing else.

    Only what names the meeting — its keys, the event id, the original start
    that is part of an occurrence's key — and Google's `updated`, which orders
    it. No title, time, people, place or agenda. Its id is the same from every
    mailbox, so racing copies collapse.
    """
    return CalendarRecord(
        kind="withdrawn",
        version=version("withdrawn", None, {}),
        key=key,
        key_hash=key_hash(key),
        ical_uid=ical_uid,
        series_hash=key_hash(ical_uid),
        recurring=bool(item.get("recurringEventId") or item.get("recurrence")),
        original_start=event_time(item.get("originalStartTime")) if is_instance(item) else None,
        recurring_event_id=item.get("recurringEventId"),
        mailbox=mailbox.lower(),
        event_id=item.get("id") or "",
        status="withdrawn",
        updated=_updated(item),
    )


def _updated(item: dict) -> datetime | None:
    if not item.get("updated"):
        return None
    try:
        return datetime.fromisoformat(item["updated"].replace("Z", "+00:00"))
    except ValueError:
        return None


def has_external(item: dict, domain: str) -> bool:
    attendees, _ = people(item, domain)
    return any(not a.internal for a in attendees)


def reminder_wanted(item: dict, domain: str) -> str | None:
    """Why no "starting soon" for this occurrence, or None when it is wanted.

    The anti-flood rule: a one-off meeting is always reminded; an
    occurrence of a series only when somebody outside the workspace is invited,
    or when it was moved off its series slot. A daily internal stand-up is the
    same meeting every day and a reminder of it says nothing; a recurring client
    call, or this week's stand-up moved to Thursday, does.
    """
    start = item.get("start") or {}
    if not start.get("dateTime"):
        return "all-day"
    if not item.get("recurringEventId"):
        return None
    if has_external(item, domain):
        return None
    original = item.get("originalStartTime")
    if original and canonical(original) != canonical(start):
        return None
    return "routine occurrence"


def within(moment: datetime, start: datetime, lead: timedelta) -> bool:
    return moment < start <= moment + lead
