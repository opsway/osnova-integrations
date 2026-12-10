"""What one deployment hears: its streams, and, for another OSNOVA instance, only listed people.

A second deployment of this connector feeds a different OSNOVA instance's Mind from the same
topics (README, "A second deployment, for another OSNOVA instance"). Mind has no privacy screen:
everything it is sent is readable across the receiving organization, so such a deployment sends
only the records of the people it lists (`MAILBOXES`):

  email     a record whose `mailbox` is listed
  calendar  a record whose `mailbox` is listed
  grain     a recording one of whose people is listed: its owner, a recorder, an attendee or
            someone invited (sync/grain `stream.build_record`); its action items go with it
  the rest  (jira, github, orc, jira-support) refused: their records are not any one person's

`STREAMS` names the streams a deployment takes (its push subscriptions, deploy/50_subscriptions.sh);
a push on any other endpoint is refused too. Empty `MAILBOXES` and every stream, the defaults,
change nothing.
"""

from __future__ import annotations

import re

# Every endpoint's stream, in the order deploy/50_subscriptions.sh subscribes them.
STREAMS = ("email", "jira", "calendar", "grain", "github", "orc", "jira-support")
# The streams whose records are some person's, so a list of people can decide them.
PERSONAL = ("email", "calendar", "grain")
# One address: a local part, @, a domain with a dot; no spaces, commas or second @.
ADDRESS = re.compile(r"^[^@\s,]+@[^@\s,.]+(\.[^@\s,.]+)+$")

NOT_THIS_STREAM = "not this deployment's stream"
NOT_LISTED = "not a listed mailbox"
NO_ONE_LISTED = "no listed person took part"


def mailboxes(raw: str) -> frozenset[str]:
    """`MAILBOXES` as lower-cased addresses. Raises ValueError, naming the entry, for one that
    isn't an address: a service with a wrong list should not start."""
    out = set()
    for entry in (e.strip().lower() for e in raw.split(",")):
        if not entry:
            continue
        if not ADDRESS.match(entry):
            raise ValueError(f"MAILBOXES: {entry!r} is not an email address")
        out.add(entry)
    return frozenset(out)


def streams(raw: str) -> frozenset[str]:
    """`STREAMS` as stream names; empty is every stream. Raises ValueError for an unknown one."""
    out = {e.strip().lower() for e in raw.split(",") if e.strip()}
    unknown = sorted(out - set(STREAMS))
    if unknown:
        raise ValueError(f"STREAMS: {', '.join(unknown)} not one of {', '.join(STREAMS)}")
    return frozenset(out or STREAMS)


def grain_people(record: dict) -> set[str]:
    """A recording's people by address: its owner, recorders and participants (attended or
    invited)."""
    listed = [record.get("owner") or {}, *(record.get("recorders") or [])]
    listed += record.get("participants") or []
    return {
        (p.get("email") or "").strip().lower()
        for p in listed
        if isinstance(p, dict) and (p.get("email") or "").strip()
    }


def stream_refusal(kind: str, taken: frozenset[str], listed: frozenset[str]) -> str | None:
    """Why a deployment doesn't take this stream at all, or None."""
    if kind not in taken or (listed and kind not in PERSONAL):
        return NOT_THIS_STREAM
    return None


def record_refusal(kind: str, record: dict, listed: frozenset[str]) -> str | None:
    """Why a record isn't for a deployment that lists its people, or None. No list: None."""
    if not listed:
        return None
    if kind in ("email", "calendar"):
        mailbox = record.get("mailbox")
        if not isinstance(mailbox, str) or mailbox.strip().lower() not in listed:
            return NOT_LISTED
        return None
    if kind == "grain":
        return None if grain_people(record) & listed else NO_ONE_LISTED
    return NOT_THIS_STREAM
