"""google-reader's calendar records (readers/google, `CalendarRecord`) as OSNOVA events.

The reader publishes one record per change to a meeting — created, moved, cancelled, attendees
changed, description changed — and one "starting soon" per meeting about to start (readers/google
Each becomes one event:

  id       gcal:<key hash>:<kind>:<version>, the reader's own idempotency key: the same change seen
           in every attendee's calendar is one id, and Mind skips an id it has seen
  refs     the meeting, gcal:<instance>:event:<hash of its iCalUID>, labelled with its title (Mind
           keeps a ref's latest label, so a renamed meeting is renamed everywhere); every occurrence
           of a series meets the series there
  people   organizer and attendees as email:<instance>:<address>, the email mapping's uids, so a
           meeting meets its attendees' mail

Private/confidential events and availability blocks never leave the reader; they are refused here
too, as the email mapping refuses a Private thread. Mind has no privacy
screen: it keeps up to 1,500 characters of every event it is sent (the text, else its summary),
readable across the organization.

The reader publishes every fact change, because the graph subscribes to the same topic;
each consumer drops what it has no use for. Mind gets exactly the six
kinds below, never a record marked `past` (a meeting already over when the change was read), and
never the graph's kinds: `baseline` (what was on a calendar at go-live), `retitled`, `responses`
(an RSVP), `organizer`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .email import person_uid

SUMMARY_MAX = 200_000
TITLE_MAX = 300
LABEL_MAX = 200
KINDS = ("created", "moved", "cancelled", "attendees", "description", "starting_soon")
# Published by the reader for the graph's calendar lane; not events for Mind.
GRAPH_ONLY_KINDS = ("baseline", "retitled", "responses", "organizer")
# A meeting said before, now private: for subscribers that mirror state (the graph) to stop.
# Contentless, and never an event for Mind.
WITHDRAWN = "withdrawn"
PRIVATE_VISIBILITY = {"private", "confidential"}
NOT_SENT_TYPES = {"outOfOffice", "focusTime", "workingLocation"}


def is_private(r: dict) -> bool:
    """Never to Mind: the owner hid it, or it is somebody's availability, not a meeting."""
    return (r.get("visibility") or "default") in PRIVATE_VISIBILITY or (
        r.get("event_type") or "default"
    ) in NOT_SENT_TYPES


def for_graph_only(r: dict) -> bool:
    """A record Mind would not have seen before the graph subscribed: drop it here."""
    return r.get("kind") in GRAPH_ONLY_KINDS or bool(r.get("past"))


def _zone(name: str | None):
    try:
        return ZoneInfo(name) if name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def _moment(t: dict | None) -> datetime | None:
    if not t or not t.get("date_time"):
        return None
    try:
        dt = datetime.fromisoformat(t["date_time"].replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _day(dt: datetime) -> str:
    return f"{dt:%a} {dt.day} {dt:%b}"


def when(t: dict | None) -> str:
    """`Tue 4 Nov 14:00`, in the meeting's own zone; `Tue 4 Nov` for an all-day event."""
    if not t:
        return "an unknown time"
    dt = _moment(t)
    if dt is None:
        if t.get("date"):
            try:
                return _day(datetime.fromisoformat(t["date"]))
            except ValueError:
                return t["date"]
        return "an unknown time"
    local = dt.astimezone(_zone(t.get("time_zone")))
    return f"{_day(local)} {local:%H:%M}"


def span(start: dict | None, end: dict | None) -> str:
    """`Tue 4 Nov 2026, 14:00–15:00 (Europe/Berlin)`."""
    s, e = _moment(start), _moment(end)
    if s is None:
        if start and start.get("date"):
            return f"{when(start)} (all day)"
        return "an unknown time"
    zone_name = (start or {}).get("time_zone")
    zone = _zone(zone_name)
    s = s.astimezone(zone)
    out = f"{_day(s)} {s.year}, {s:%H:%M}"
    if e is not None:
        e = e.astimezone(zone)
        out += f"–{e:%H:%M}" if e.date() == s.date() else f" – {_day(e)} {e:%H:%M}"
    return out + (f" ({zone_name})" if zone_name else " (UTC)")


def _who(p: dict) -> str:
    name = (p.get("name") or "").strip()
    return f"{name} <{p['email']}>" if name else p["email"]


def _noun(r: dict) -> str:
    owner = (r.get("mailbox") or "").lower()
    others = [a for a in r.get("attendees") or [] if (a.get("email") or "").lower() != owner]
    return "Meeting" if others else "Event"


def title(r: dict) -> str:
    name = (r.get("title") or "").strip() or "(no title)"
    noun, kind = _noun(r), r.get("kind")
    if kind == "created":
        text = f"{noun} {name} scheduled for {when(r.get('start'))}"
    elif kind == "moved":
        text = f"{noun} {name} moved to {when(r.get('start'))}"
    elif kind == "cancelled":
        text = f"{noun} {name} on {when(r.get('start'))} cancelled"
    elif kind == "attendees":
        change = [f"+{a}" for a in r.get("attendees_added") or []]
        change += [f"−{a}" for a in r.get("attendees_removed") or []]
        text = f"{noun} {name}: attendees changed" + (f" ({', '.join(change)})" if change else "")
    elif kind == "description":
        text = f"{noun} {name}: agenda updated"
    else:
        start, seen = _moment(r.get("start")), r.get("observed_at")
        minutes = None
        if start and seen:
            try:
                at = datetime.fromisoformat(seen.replace("Z", "+00:00"))
                minutes = max(1, round((start - at).total_seconds() / 60))
            except ValueError:
                minutes = None
        text = f"{name} starts in {minutes or 30} min"
    return text[:TITLE_MAX]


def summary(r: dict) -> str:
    lines = [f"When: {span(r.get('start'), r.get('end'))}"]
    rules = [x.split(":", 1)[-1] for x in r.get("recurrence") or [] if x.startswith("RRULE")]
    if rules:
        lines.append(f"Repeats: {'; '.join(rules)}")
    if r.get("kind") == "moved" and r.get("previous_start"):
        lines.append(f"Was: {span(r.get('previous_start'), r.get('previous_end'))}")
    if r.get("status") == "cancelled":
        lines.append("Status: cancelled")
    if r.get("organizer"):
        lines.append(f"Organizer: {_who(r['organizer'])}")
    attendees = r.get("attendees") or []
    if attendees:
        listed = []
        for a in attendees:
            extra = ", ".join(x for x in (a.get("response"), a.get("optional") and "optional") if x)
            listed.append(_who(a) + (f" ({extra})" if extra else ""))
        lines.append(f"Attendees: {'; '.join(listed)}")
    if r.get("attendees_added"):
        lines.append(f"Added: {', '.join(r['attendees_added'])}")
    if r.get("attendees_removed"):
        lines.append(f"Removed: {', '.join(r['attendees_removed'])}")
    where = [x for x in (r.get("location"), *(r.get("rooms") or [])) if x]
    if where:
        lines.append(f"Where: {'; '.join(where)}")
    if r.get("conference_link"):
        lines.append(f"Video: {r['conference_link']}")
    if r.get("html_link"):
        lines.append(f"Calendar: {r['html_link']}")
    if (r.get("description") or "").strip():
        lines.append("")
        lines.append("Agenda:")
        lines.append(r["description"].strip())
    return "\n".join(lines)[:SUMMARY_MAX]


def event_uid(instance: str, r: dict) -> str:
    return f"gcal:{instance}:event:{r['series_hash']}"


def people(r: dict, instance: str) -> list[dict]:
    out: dict[str, dict] = {}
    org = r.get("organizer")
    for p, part in [(org, "organizer")] + [
        (a, "optional" if a.get("optional") else "attendee") for a in r.get("attendees") or []
    ]:
        if not p or not p.get("email"):
            continue
        address = p["email"].lower()
        if address in out:
            continue
        out[address] = {
            **({"name": p["name"]} if p.get("name") else {}),
            "email": address,
            "part": part,
            "uid": person_uid(instance, address),
        }
    return list(out.values())


def to_event(r: dict, instance: str) -> dict | None:
    """One calendar record as an event, or None when it makes none."""
    kind = r.get("kind")
    if kind == WITHDRAWN or kind not in KINDS or not r.get("key_hash") or not r.get("series_hash"):
        return None
    if for_graph_only(r):
        return None
    if is_private(r):
        return None
    name = (r.get("title") or "").strip()
    ref = {"uid": event_uid(instance, r)}
    if name:
        ref["label"] = name[:LABEL_MAX]
    t = r.get("observed_at") if kind == "starting_soon" else r.get("updated")
    return {
        "id": f"gcal:{r['key_hash']}:{kind}:{r.get('version') or 'v'}",
        "t": t or r.get("observed_at") or datetime.now(UTC).isoformat(),
        "source": "calendar",
        "type": f"meeting.{kind}",
        "title": title(r),
        "summary": summary(r),
        "people": people(r, instance),
        "refs": [ref],
    }
