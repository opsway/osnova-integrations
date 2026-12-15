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
           labelled with its title and carrying Grain's link as its `url`, so Mind's ref and
           the graph's node are one name and every memory of the event leads to the recording;
           the calendar meeting, gcal:<instance>:event:<hash of the iCalUID> (the calendar
           mapping's uid), when Grain matched the invitation, so the recording meets the meeting
  people   recorder and participants with an address, as email:<instance>:<address>; when the
           event carries notes, the record's `owner` (who captured it) has the part `owner`:
           the event is theirs, and Mind gives what no agent takes to their agent. Without
           notes they stay a `recorder`: there is nothing to give
  sections Grain's notes in the parts Mind reads them in (OSNOVA's openspec
           mind-event-sections): one per headed part of the summary, then one per action item.
           The lines above the summary (when, who, the link, the sensitive line) are in the
           event's text only, never a section, so no memory is made of them alone

And for Mind's direct asks (OSNOVA's openspec mind-direct-asks): on a `notes` record, each action
item Grain gives a person with an address (its own, or the address of the meeting's person of that
name) is an event of its own, `action.assigned`:

  id       grain:<recording id>:action:<sha256 of the address and the item's text, 16 hex>, so
           notes updated again send the same id for the same item, and Mind keeps one
  title    "Action item for <name>: <text>"
  summary  the whole meeting, as the notes event says it: one item alone is too short for Mind to
           tell which of the person's agents it is for
  sections one, the item itself ("Action item: <text> (<who>)"): the notes event already
           brings the meeting's sections, and a copy of each per item would be the same memories
           presented again
  people   the assignee, part `assignee`; no `by`: Grain wrote it, and an item the recorder gave
           themselves is still asked of them; no `owner`: the item is asked of its assignee, and
           the notes event already takes what nobody claims to the recorder's agent
  refs     the meeting's

Never the transcript: the record carries none. Every recording goes, including those Grain
classifies `sensitive`: the event says so, with the names of the rules that matched. Mind has no
privacy screen: it keeps up to 1,500 characters of every event it is sent (the text, else its
summary), readable across the organization. A recording Grain shares with named people only
(`restricted`) reaches this connector only where grain-sync's `SKIP_RESTRICTED` is false, and is
then sent like any other.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import UTC, datetime

from .email import person_uid

SUMMARY_MAX = 200_000
TITLE_MAX = 300
LABEL_MAX = 200
URL_MAX = 500
KINDS = ("recorded", "notes")
# Published for consumers other than Mind, or never meant to be news.
NOT_FOR_MIND = ("baseline", "updated", "deleted")
SENSITIVE = "sensitive"
# Mind's limits for an event's sections (osnova-platform mind/src/sections.ts). A section memory
# is a context line Mind writes (title, date, people: up to 200 characters), a line break and the
# section, together at most 1,500 (`SHORT`). Mind cuts a longer section and joins those past 16
# itself, but a part it cuts loses its heading and a joined one its last words: cut here, each
# part under its heading, so Mind takes them as sent. Mind counts as JavaScript does, in UTF-16
# units (an emoji is two), so lengths here are counted the same way (`_units`).
SECTION_MAX = 1_299
SECTIONS_MAX = 16
HEADING_MAX = 200

# Markdown as Mind reads it (osnova-platform lib/charter-headings.ts): `#` to `######`, none in a
# fenced code block.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")
_SENTENCE_END = re.compile(r"""[.!?…]["')\]]?(?=\s)""")
_LAST_GAP = re.compile(r"\s+\S*$")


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
        lines += [f"- {_item(item)}" for item in items]
    return "\n".join(lines)[:SUMMARY_MAX]


def _item(item: dict) -> str:
    """An action item's text, and who it is for when Grain says."""
    who = _who(item.get("assignee") or {})
    return (item.get("text") or "").strip() + (f" ({who})" if who else "")


def _topics(text: str) -> list[tuple[str, str]]:
    """Grain's summary at its headings: (heading, words), "" for the words before the first.

    A heading with nothing under it (one that only groups the headings below) makes none.
    """
    found: list[tuple[str, list[str]]] = [("", [])]
    fence = None
    for line in text.split("\n"):
        f = _FENCE.match(line)
        if fence:
            if f and f[1].startswith(fence) and not f[2].strip():
                fence = None
        elif f and not (f[1][0] == "`" and "`" in f[2]):
            fence = f[1]
        elif h := _HEADING.match(line):
            found.append((h[1].strip(), []))
            continue
        found[-1][1].append(line)
    topics = [(heading, "\n".join(lines).strip()) for heading, lines in found]
    return [(heading, words) for heading, words in topics if words]


def _units(text: str) -> int:
    """A text's length as Mind counts it: UTF-16 units."""
    return len(text.encode("utf-16-le")) // 2


def _head(text: str, most: int) -> str:
    """The longest start of a text within `most` UTF-16 units, never half a character."""
    if len(text) * 2 <= most:
        return text
    left = most
    for n, c in enumerate(text):
        left -= 2 if ord(c) > 0xFFFF else 1
        if left < 0:
            return text[:n]
    return text


def _sentence_end(text: str, within: int) -> int:
    """Where the last sentence ends in a text's first `within` characters; 0 for none."""
    ends = (m.end() for m in _SENTENCE_END.finditer(text[: within + 1]))
    return max(ends, default=0)


def _word_gap(text: str, within: int) -> int:
    """Where the last whole word ends in a text's first `within` characters; 0 for none."""
    if text[within : within + 1].isspace():
        return within
    gap = _LAST_GAP.search(text[:within])
    return gap.start() if gap else 0


def _pieces(paragraph: str, most: int) -> list[str]:
    """A paragraph in pieces of at most `most`: cut at a sentence end, else between two words.

    Only a single word longer than `most` is cut inside, between two characters.
    """
    out = []
    p = paragraph.strip()
    while _units(p) > most:
        within = len(_head(p, most))
        end = _sentence_end(p, within) or _word_gap(p, within) or within
        out.append(p[:end].strip())
        p = p[end:].strip()
    return [*out, p] if p else out


def _first(section: str, most: int) -> str:
    """A section's first words within `most`: up to its last sentence end or line break there.

    Whichever of the two keeps more (a list's lines end with no full stop); with neither,
    its last whole word.
    """
    if _units(section) <= most:
        return section
    within = len(_head(section, most))
    end = max(_sentence_end(section, within), section.rfind("\n", 0, within + 1))
    return section[: end if end > 0 else _word_gap(section, within) or within].rstrip()


def _parts(heading: str, words: str) -> list[str]:
    """One headed part as sections of at most `SECTION_MAX`, each starting with the heading.

    Cut as Mind cuts (mind/src/sections.ts): at paragraph breaks, and a longer paragraph at a
    sentence end.
    """
    heading = _head(heading, HEADING_MAX)
    room = SECTION_MAX - (_units(heading) + 1 if heading else 0)
    out: list[str] = []
    part = ""
    for paragraph in _PARAGRAPH_BREAK.split(words):
        for piece in _pieces(paragraph, room):
            if part and _units(part) + 2 + _units(piece) > room:
                out.append(part)
                part = ""
            part = f"{part}\n\n{piece}" if part else piece
    if part:
        out.append(part)
    return [f"{heading}\n{p}" if heading else p for p in out]


def _at_most(found: list[str], most: int) -> list[str]:
    """Past `most` sections, the two neighbours shortest together become one (Mind's rule).

    A joined one over `SECTION_MAX` keeps its first words (`_first`): the rest is in the
    event's text.
    """
    out = list(found)
    while len(out) > most:
        at = min(range(len(out) - 1), key=lambda k: _units(out[k]) + _units(out[k + 1]))
        out[at : at + 2] = [f"{out[at]}\n\n{out[at + 1]}"]
    return [_first(s, SECTION_MAX) for s in out]


def sections(r: dict) -> list[str]:
    """Grain's notes as Mind's sections: the summary's headed parts, then each action item.

    Each is at most `SECTION_MAX` characters and there are at most `SECTIONS_MAX`, so Mind
    keeps them as sent. A summary with no heading is one section (more when it is long). None
    without notes. Mind reads a text of at most 1,500 characters as one section whatever is
    sent, so a short meeting stays one memory.
    """
    out: list[str] = []
    for heading, words in _topics((r.get("summary") or "").strip()):
        out += _parts(heading, words)
    for item in r.get("action_items") or []:
        if (item.get("text") or "").strip():
            out += _parts("", f"Action item: {_item(item)}")
    return _at_most(out, SECTIONS_MAX)


def people(r: dict, instance: str, *, owned: bool = False) -> list[dict]:
    """The meeting's people; `owned`: the event carries notes, so its owner is marked."""
    out: dict[str, dict] = {}
    # Whose the meeting is (sync/grain: the first recorder), first: an address keeps one part.
    # Only with notes: Mind gives an owner's agent what nobody takes, and without notes that
    # would be an event with nothing in it.
    listed = [(r["owner"], "owner")] if owned and r.get("owner") else []
    listed += [(p, "recorder") for p in r.get("recorders") or []]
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
    if (r.get("url") or "").strip():
        # Mind keeps a ref's url with its label and shows it with every memory that names it.
        ref["url"] = r["url"].strip()[:URL_MAX]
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
            "sections": _parts("", f"Action item: {_item(item)}")[:1],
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
    parts = sections(r)
    return {
        "id": event_id,
        "t": t or datetime.now(UTC).isoformat(),
        "source": "grain",
        "type": f"meeting.{kind}",
        "title": title(r),
        "summary": summary(r),
        **({"sections": parts} if parts else {}),
        "people": people(r, instance, owned=bool(parts)),
        "refs": refs(r, instance),
    }
