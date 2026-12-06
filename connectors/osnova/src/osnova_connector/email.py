"""The email reader's records (readers/google, `MessageRecord`) as OSNOVA events.

One id per email in every mailbox
(`email:<Message-ID>`), noise skipped without a model, a thread labelled Private never sent.
No privacy screen anywhere: Mind keeps up to 1,500 characters of every event it is sent (the
text, else its summary), readable across the organization; what must stay private is never sent
(a thread labelled Private).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

# Mind takes an event's text whole up to this and summarizes it itself.
SUMMARY_MAX = 200_000
CONTEXT_MESSAGES = 3
CONTEXT_CHARS = 1_500

ROBOT = re.compile(
    r"^(no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|bounces?|notifications?|"
    r"notify|calendar-notification|calendar-server)([+.-][^@]*)?@",
    re.I,
)
# Jira Cloud's notifications (jira@<site>.atlassian.net): sync/jira already sends the same
# change as a Jira event, and the email's own id would make Mind take it for a new one. Due-date
# reminders come from here too; Mind has the due date from the issue's event.
JIRA_NOTIFICATION = re.compile(r"^jira@[a-z0-9-]+\.atlassian\.net$", re.I)
NOISY_LABELS = {
    "CATEGORY_PROMOTIONS",
    "CATEGORY_SOCIAL",
    "CATEGORY_FORUMS",
    "SPAM",
    "TRASH",
    "DRAFT",
}
CALENDAR = re.compile(
    r"^(invitation|updated invitation|invitation updated|accepted|declined|tentatively accepted|"
    r"canceled event|cancelled event)( with note)?:",
    re.I,
)


def email_id(r: dict) -> str:
    """The same email in every mailbox: Mind ignores an id it has seen, so the copies collapse."""
    rfc = (r.get("rfc822_message_id") or "").strip()
    return f"email:{rfc}" if rfc else f"email:{r['mailbox'].lower()}:{r['gmail_id']}"


def noise(r: dict) -> str | None:
    """Why an email is noise, or None: robots, Jira's notifications, Gmail's promotions and
    social, calendar notices."""
    sender = ((r.get("sender") or {}).get("email") or "").strip()
    if ROBOT.match(sender):
        return "automatic sender"
    if JIRA_NOTIFICATION.match(sender):
        return "Jira notification"
    if NOISY_LABELS & set(r.get("label_ids") or []):
        return "promotions, social or spam"
    if CALENDAR.match((r.get("subject") or "").strip()):
        return "calendar notice"
    for a in r.get("attachments") or []:
        if a.get("mime_type") in ("text/calendar", "application/ics"):
            return "calendar notice"
    return None


def is_private(r: dict) -> bool:
    """A thread its owner labelled Private, or anything under Private/, never goes to Mind."""
    for name in r.get("label_names") or []:
        n = str(name).strip().lower()
        if n == "private" or n.startswith("private/"):
            return True
    return False


def _part(s: str) -> str:
    return re.sub(r"\s+", "_", s.strip())


def person_uid(instance: str, address: str) -> str:
    return f"email:{instance}:{_part(address.lower())}"


def _context(r: dict) -> str:
    before = [
        m
        for m in (r.get("thread_context") or [])[-CONTEXT_MESSAGES:]
        if (m.get("body_text") or "").strip()
    ]
    if not before:
        return ""
    lines = []
    for m in before:
        who = (
            (m.get("sender") or {}).get("name") or (m.get("sender") or {}).get("email") or "someone"
        )
        when = f" ({m['sent_at'][:10]})" if m.get("sent_at") else ""
        lines.append(f"{who}{when}: {m['body_text'].strip()[:CONTEXT_CHARS]}")
    return "\n\nEarlier in the thread:\n" + "\n\n".join(lines)


def to_event(r: dict, instance: str) -> dict:
    """The email as an OSNOVA event: who, what, the thread and the people as refs."""
    people = []
    for part, ps in (
        ("from", [r.get("sender")] if r.get("sender") else []),
        ("to", r.get("to") or []),
        ("cc", r.get("cc") or []),
    ):
        for p in ps:
            if not p or not p.get("email"):
                continue
            people.append(
                {
                    **({"name": p["name"]} if p.get("name") else {}),
                    "email": p["email"].lower(),
                    "part": part,
                    "uid": person_uid(instance, p["email"]),
                }
            )
    refs = []
    thread = (r.get("thread_key") or "").strip()
    if thread:
        refs.append(
            {
                "uid": f"gmail:{instance}:thread:{_part(thread)}",
                "label": (r.get("subject") or "an email thread")[:120],
            }
        )
    refs.append(
        {"uid": person_uid(instance, r["mailbox"]), "label": f"the mailbox {r['mailbox'].lower()}"}
    )
    summary = f"{r.get('body_text') or ''}{_context(r)}".strip()[:SUMMARY_MAX]
    return {
        "id": email_id(r),
        "t": r.get("sent_at") or datetime.now(UTC).isoformat(),
        "source": "gmail",
        "type": "email",
        "title": ((r.get("subject") or "").strip() or "(no subject)")[:300],
        **({"summary": summary} if summary else {}),
        "people": people,
        "refs": refs,
    }
