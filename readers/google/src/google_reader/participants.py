"""Outside parties whose email this reader never publishes (`EXCLUDED_EMAIL_PARTICIPANTS`).

A message is excluded when an entry is among its participants, or among the participants of any
earlier message of its thread: an internal reply to mail once sent to an excluded party quotes
it. Decided from headers alone, before a body is extracted, embedded or published. Matching
addresses is not data-loss prevention: a forward, an address typed into a body or a thread
Gmail did not join are not caught.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from email.utils import getaddresses

PARTICIPANT_HEADERS = ("From", "Sender", "To", "Cc", "Bcc", "Reply-To")
_WANTED = {h.lower() for h in PARTICIPANT_HEADERS}
# An address, or a domain with a dot: lower-case letters, digits and dashes in its labels.
ENTRY = re.compile(r"^([^@\s,]+@)?[a-z0-9-]+(\.[a-z0-9-]+)+$")


def parse(raw: str) -> frozenset[str]:
    """Raises ValueError naming the entry that is neither an address nor a domain: a reader with
    a malformed list must not start and publish what the list meant to keep out."""
    out = set()
    for entry in (e.strip().lower() for e in raw.split(",")):
        if not entry:
            continue
        if not ENTRY.match(entry):
            raise ValueError(f"EXCLUDED_EMAIL_PARTICIPANTS: {entry!r} is not an address or domain")
        out.add(entry)
    return frozenset(out)


def of(raw_message: dict) -> set[str]:
    values = [
        h.get("value") or ""
        for h in (raw_message.get("payload") or {}).get("headers") or []
        if (h.get("name") or "").lower() in _WANTED
    ]
    return {a.strip().lower() for _, a in getaddresses(values) if "@" in a}


def _matches(address: str, entry: str) -> bool:
    if "@" in entry:
        return address == entry
    domain = address.rpartition("@")[2]
    return domain == entry or domain.endswith("." + entry)


def excluded(messages: Iterable[dict], entries: frozenset[str]) -> bool:
    if not entries:
        return False
    return any(_matches(a, e) for m in messages for a in of(m) for e in entries)
