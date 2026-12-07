"""grain-sync's recording records (sync/grain, `stream.build_record`) as OSNOVA events.

grain-sync publishes one record per fact change about a Grain recording to `grain-ingested`
Mind takes two kinds:

  recorded  a meeting was recorded: when, who, the link, and Grain's notes when it has them
  notes     Grain's summary or action items appeared (or changed) after the recording was told

and drops the rest (`updated`, `deleted`, and `baseline` should one ever be published), as the
calendar mapping drops the graph's kinds. Each becomes one event:

  id       grain:<recording id>:recorded, grain:<recording id>:notes:<notes version>, so a
           redelivery or a re-run is the same id and Mind keeps one
  refs     the recording by the graph's uid, grain:<instance>:meeting:<id> (the record's `uid`),
           labelled with its title, so Mind's ref and the graph's node are one name; the calendar
           meeting, gcal:<instance>:event:<hash of the iCalUID> (the calendar mapping's uid),
           when Grain matched the invitation, so the recording meets the meeting
  people   recorder and participants with an address, as email:<instance>:<address>

And for Mind's direct asks (OSNOVA's openspec mind-direct-asks): on a `notes` record, each action
item Grain gives a person with an address (its own, or the address of the meeting's person of that
name) is an event of its own, `action.assigned`:

  id       grain:<recording id>:action:<sha256 of the address and the item's text, 16 hex>, so
           notes updated again send the same id for the same item, and Mind keeps one
  title    "Action item for <name>: <text>"
  summary  the whole meeting, as the notes event says it: one item alone is too short for Mind to
           tell which of the person's agents it is for
  people   the assignee, part `assignee`; no `by`: Grain wrote it, and an item the recorder gave
           themselves is still asked of them
  refs     the meeting's

Never the transcript: the record carries none. Every recording goes, including those Grain
classifies `sensitive`: the event says so, with the names of the rules that matched. Mind has no
privacy screen: it keeps up to 1,500 characters of every event it is sent (the text, else its
summary), readable across the organization; what must stay private is never sent (a restricted
recording).
"""

from __future__ import annotations

import hashlib
import unicodedata
from datetime import UTC, datetime

from .email import person_uid

SUMMARY_MAX = 200_000
TITLE_MAX = 300
LABEL_MAX = 200
KINDS = ("recorded", "notes")
# Published for consumers other than Mind, or never meant to be news.
NOT_FOR_MIND = ("baseline", "updated", "deleted")
SENSITIVE = "sensitive"


def sensitivity_line(r: dict) -> str | None:
    """Grain's classification, for Mind to weigh: only when Grain flagged the meeting."""
    if (r.get("sensitivity") or "").strip().lower() != SENSITIVE:
        return None
    rules = [x for x in r.get("sensitivity_rules") or [] if x]
    return "Grain flags this meeting as sensitive" + (f": {', '.join(rules)}" if rules else "")


def calendar_uid(instance: str, ical_uid: str) -> str:
    """The calendar mapping's meeting uid: readers/google's `series_hash`, sha256[:24]."""
    return f"gcal:{instance}:event:{hashlib.sha256(ical_uid.encode()).hexdigest()[:24]}"


def recording_uid(instance: str, r: dict) -> str:
    """The graph's uid for the meeting (sync/grain `Settings.meeting_uid`), as jira's are."""
    return f"grain:{instance}:meeting:{r['recording_id']}"


def _moment(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def span(start: str | None, end: str | None) -> str:
    """`Thu 29 Oct 2026, 14:00–14:45 (UTC)`: Grain states times in UTC."""
    s, e = _moment(start), _moment(end)
    if s is None:
        return "an unknown time"
    s = s.astimezone(UTC)
    out = f"{s:%a} {s.day} {s:%b} {s.year}, {s:%H:%M}"
    if e is not None:
        e = e.astimezone(UTC)
        out += f"–{e:%H:%M}" if e.date() == s.date() else f" – {e:%a} {e.day} {e:%b} {e:%H:%M}"
    return out + " (UTC)"


def _who(p: dict) -> str:
    name, email = (p.get("name") or "").strip(), (p.get("email") or "").strip()
    if name and email and name.lower() != email.lower():
        return f"{name} <{email}>"
    return name or email


def _title_of(r: dict) -> str:
    return (r.get("title") or "").strip() or "(untitled recording)"


def title(r: dict) -> str:
    name = _title_of(r)
    if r.get("kind") == "notes":
        text = f"Notes from {name}" if r.get("notes_first") else f"Notes updated: {name}"
    else:
        text = f"Recorded: {name}"
    return text[:TITLE_MAX]


def summary(r: dict) -> str:
    lines = [f"When: {span(r.get('started_at'), r.get('ended_at'))}"]
    if r.get("owner"):
        lines.append(f"Recorded by: {_who(r['owner'])}")
    attended = [_who(p) for p in r.get("participants") or [] if p.get("attended")]
    invited = [_who(p) for p in r.get("participants") or [] if not p.get("attended")]
    unnamed = [n for n in r.get("unresolved_participants") or [] if n]
    if attended or unnamed:
        lines.append(f"Participants: {'; '.join(attended + unnamed)}")
    if invited:
        lines.append(f"Invited, not seen: {'; '.join(invited)}")
    if r.get("url"):
        lines.append(f"Recording: {r['url']}")
    flagged = sensitivity_line(r)
    if flagged:
        lines.append(flagged)
    if (r.get("summary") or "").strip():
        lines += ["", "Summary:", r["summary"].strip()]
    items = r.get("action_items") or []
    if items:
        lines += ["", "Action items:"]
        for item in items:
            who = _who(item.get("assignee") or {})
            lines.append(f"- {item.get('text', '').strip()}" + (f" ({who})" if who else ""))
    return "\n".join(lines)[:SUMMARY_MAX]


def people(r: dict, instance: str) -> list[dict]:
    out: dict[str, dict] = {}
    listed = [(p, "recorder") for p in r.get("recorders") or []]
    listed += [(p, "attendee" if p.get("attended") else "invited")
               for p in r.get("participants") or []]
    for p, part in listed:
        address = (p.get("email") or "").strip().lower()
        if not address or address in out:
            continue
        out[address] = {
            **({"name": p["name"]} if p.get("name") else {}),
            "email": address,
            "part": part,
            "uid": person_uid(instance, address),
        }
    return list(out.values())


def refs(r: dict, instance: str) -> list[dict]:
    ref = {"uid": recording_uid(instance, r)}
    name = (r.get("title") or "").strip()
    if name:
        ref["label"] = name[:LABEL_MAX]
    out = [ref]
    if (r.get("ical_uid") or "").strip():
        # Unlabelled: the calendar names its own meeting, and a label here would overwrite it.
        out.append({"uid": calendar_uid(instance, r["ical_uid"].strip())})
    return out


def _plain(name: str) -> str:
    """A name compared as people type it: no accents, ł as l, lowercase, single spaces."""
    flat = unicodedata.normalize("NFKD", name.replace("ł", "l").replace("Ł", "L"))
    return " ".join("".join(c for c in flat if not unicodedata.combining(c)).lower().split())


def _assignee(item: dict, r: dict) -> tuple[str, str] | None:
    """An item's assignee as (name, address): Grain's, else the meeting's person of that name's."""
    a = item.get("assignee") or {}
    name = (a.get("name") or "").strip()
    address = (a.get("email") or "").strip().lower()
    if not address and name:
        people = [r.get("owner") or {}, *(r.get("recorders") or []), *(r.get("participants") or [])]
        named = {
            (p.get("email") or "").strip().lower()
            for p in people
            if p.get("name") and _plain(p["name"]) == _plain(name)
        }
        named.discard("")
        # One address for the name, or none: two people of one name is nobody's ask.
        address = named.pop() if len(named) == 1 else ""
    return (name or address, address) if address else None


def action_events(r: dict, instance: str) -> list[dict]:
    """A notes record's action items given to someone with an address, each an `action.assigned`."""
    if r.get("kind") != "notes" or not r.get("recording_id") or not r.get("notes_version"):
        return []
    out: dict[str, dict] = {}
    meeting = f"From the meeting: {_title_of(r)}\n{summary(r)}"[:SUMMARY_MAX]
    for item in r.get("action_items") or []:
        text = (item.get("text") or "").strip()
        who = _assignee(item, r) if text else None
        if not who:
            continue
        name, address = who
        key = hashlib.sha256(f"{address}\n{text}".encode()).hexdigest()[:16]
        event_id = f"grain:{r['recording_id']}:action:{key}"
        out[event_id] = {
            "id": event_id,
            "t": r.get("observed_at") or datetime.now(UTC).isoformat(),
            "source": "grain",
            "type": "action.assigned",
            "title": f"Action item for {name}: {text}"[:TITLE_MAX],
            "summary": meeting,
            "people": [
                {
                    **({"name": name} if name != address else {}),
                    "email": address,
                    "part": "assignee",
                    "uid": person_uid(instance, address),
                }
            ],
            "refs": refs(r, instance),
        }
    return list(out.values())


def to_event(r: dict, instance: str) -> dict | None:
    """One recording record as an event, or None when it makes none."""
    kind = r.get("kind")
    if kind not in KINDS or not r.get("recording_id"):
        return None
    if kind == "notes":
        if not r.get("notes_version"):
            return None
        event_id = f"grain:{r['recording_id']}:notes:{r['notes_version']}"
        # When the notes were found: they are news now, whenever the call was.
        t = r.get("observed_at")
    else:
        event_id = f"grain:{r['recording_id']}:recorded"
        # When the call ended: an old recording newly visible is history, not news.
        t = r.get("ended_at") or r.get("started_at") or r.get("observed_at")
    return {
        "id": event_id,
        "t": t or datetime.now(UTC).isoformat(),
        "source": "grain",
        "type": f"meeting.{kind}",
        "title": title(r),
        "summary": summary(r),
        "people": people(r, instance),
        "refs": refs(r, instance),
    }
