"""jira-sync's change sets (sync/jira, `Envelope`) as OSNOVA events.

jira-sync publishes a record's current state, not what changed. So an issue's event is keyed
by a digest of the fields worth remembering (status, assignee, priority, due date, summary,
resolution): a change to any of them is a new event; a field shuffle (rank, sprint, labels)
re-publishes the same digest, which Mind has seen and ignores. A comment's event is keyed by
its id and when it was last edited, and carries its text (the topic's `text`).
An issue is named by its ref's label (its key and current summary), never in a comment's text:
Mind keeps a record's latest label, so a renamed issue is renamed under every comment. A ref
whose name isn't known goes without a label, so it can't overwrite a better one.
Uids are jira-sync's own (`jira:<site>:issue|project|comment|account:…`), so these events meet
the graph's records. Projects and accounts make no event. No worklogs: jira-sync has none.
A person is named by the envelope's `people`: by address when Jira gave one,
`email:<instance>:<address>` as mail, calendar, Grain and GitHub name them (Mind joins people
only by an identical uid), else by Jira account; with their name when known. Who they are is
never in the digest: a renamed account re-sends no issue.
A change is one reassignment from the issue's changelog: `issue.assigned` or
`issue.unassigned`, keyed by its changelog entry, with the new assignee, the previous one and who
did it. The issue's own event still says who it is on now; this says that it moved.
A status change is `issue.moved`, keyed the same way, with the statuses it
moved between and who moved it: the move itself, which the issue's own event (the status it is in
now) can't tell from a later edit to an issue already in that status.
A comment names whom it mentions, other than its author: each one in its
people (`mentioned`) and, when named, in its title, `<KEY>: comment by <author>, mentioning
<name>`, so the ask has an addressee.
"""

from __future__ import annotations

import hashlib
import json

from .email import person_uid

SUMMARY_MAX = 200_000
TITLE_MAX = 300
# Mind keeps a label of at most 200 characters (mind/src/uid.ts refsOf).
LABEL_MAX = 200
# What makes an issue's state worth an event when it changes.
STATE_FIELDS = ("status", "assignee_uid", "priority", "due_date", "summary", "resolved_at")


def _digest(record: dict) -> str:
    state = {k: record.get(k) for k in STATE_FIELDS}
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:16]


def _project_uid(uid: str, record: dict, issue_key: str) -> str | None:
    """A comment's project, as jira-sync names projects: the record's own, else its issue key's
    prefix on the comment's site (`jira:<site>:comment:…`)."""
    if record.get("project_uid"):
        return record["project_uid"]
    parts = uid.split(":")
    site = record.get("site") or (parts[1] if len(parts) > 2 and parts[0] == "jira" else "")
    project = record.get("project_key") or (issue_key.split("-", 1)[0] if "-" in issue_key else "")
    return f"jira:{site}:project:{project}" if site and project else None


def _issue_label(key: str, summary: str | None) -> str | None:
    """An issue's name for its label: its key and current summary, or none when the summary
    isn't known (a bare key would overwrite the name Mind already holds)."""
    summary = (summary or "").strip()
    return f"{key} {summary}".strip()[:LABEL_MAX] if summary else None


def _ref(uid: str, label: str | None) -> dict:
    """A ref, labelled only when the name is known."""
    label = (label or "").strip()
    return {"uid": uid, "label": label[:LABEL_MAX]} if label else {"uid": uid}


def _person(part: str, uid: str, people: dict, instance: str) -> dict:
    """An actor in the event: by address when jira-sync knew it, else by account; named when
    known."""
    known = people.get(uid) or {}
    name = (known.get("name") or "").strip()
    email = (known.get("email") or "").strip().lower()
    return {
        **({"name": name} if name else {}),
        **({"email": email} if email else {}),
        "part": part,
        "uid": person_uid(instance, email) if email else uid,
    }


def to_event(envelope: dict, instance: str) -> dict | None:
    """One envelope as an event, or None when it makes none."""
    kind = envelope.get("kind")
    uid = envelope.get("uid") or ""
    r = envelope.get("record") or {}
    people = envelope.get("people") or {}
    at = envelope.get("observed_at")
    if kind == "issue":
        if envelope.get("deleted"):
            return {
                "id": f"{uid}:deleted",
                "t": at,
                "source": "jira",
                "type": "issue.deleted",
                "title": f"{uid.rsplit(':', 1)[-1]}: deleted",
                "refs": [{"uid": uid}],
            }
        key, summary = r.get("key") or uid.rsplit(":", 1)[-1], r.get("summary") or ""
        actors = [
            _person(p, r[f"{p}_uid"], people, instance)
            for p in ("assignee", "reporter")
            if r.get(f"{p}_uid")
        ]
        assignee = next((a for a in actors if a["part"] == "assignee"), None)
        facts = [
            f"Status: {r['status']}"
            + (f" ({r['status_category']})" if r.get("status_category") else "")
            if r.get("status")
            else "",
            f"Priority: {r['priority']}" if r.get("priority") else "",
            f"Due: {r['due_date']}" if r.get("due_date") else "",
            f"Type: {r['issue_type']}" if r.get("issue_type") else "",
            f"Resolved: {r['resolved_at'][:10]}" if r.get("resolved_at") else "",
            f"Assignee: {assignee.get('name') or assignee.get('email') or 'unnamed'}"
            if assignee
            else "Unassigned",
        ]
        refs = [_ref(uid, _issue_label(key, summary))]
        if r.get("project_uid"):
            refs.append(
                _ref(r["project_uid"], envelope.get("project_name") or r.get("project_name"))
            )
        if r.get("parent_uid"):
            refs.append({"uid": r["parent_uid"]})
        state = ", ".join(
            x
            for x in (
                r.get("status"),
                r.get("priority") and f"{r['priority']} priority",
                r.get("due_date") and f"due {r['due_date']}",
            )
            if x
        )
        return {
            "id": f"{uid}:{_digest(r)}",
            "t": r.get("updated_at") or at,
            "source": "jira",
            "type": "issue",
            "title": f"{key} {summary}: {state or 'changed'}"[:TITLE_MAX],
            "summary": "\n".join(f for f in facts if f),
            "refs": refs,
            "people": actors,
        }
    if kind == "comment":
        if envelope.get("deleted"):
            return None
        text = (envelope.get("text") or "").strip()
        if not text:
            # A restricted comment (no text published) or an empty one: nothing to remember.
            return None
        version = r.get("updated_at") or r.get("created_at") or at
        edited = bool(
            r.get("updated_at") and r.get("created_at") and r["updated_at"] != r["created_at"]
        )
        key = r.get("issue_key") or r.get("key") or ""
        # The issue's current summary names the issue (its ref's label), never the comment.
        about = envelope.get("issue_summary") or r.get("issue_summary")
        by = _person("by", r["author_uid"], people, instance) if r.get("author_uid") else None
        author = (by or {}).get("name") or ""
        # Whom it asks: the accounts it mentions, but not its author.
        asked = [
            _person("mentioned", m, people, instance)
            for m in dict.fromkeys(r.get("mentioned_uids") or [])
            if m and m != r.get("author_uid")
        ]
        named = [p.get("name") or p["email"] for p in asked if p.get("name") or p.get("email")]
        refs = [{"uid": uid}]
        if r.get("issue_uid"):
            refs.append(_ref(r["issue_uid"], _issue_label(key, about)))
        project = _project_uid(uid, r, key)
        if project:
            refs.append(_ref(project, envelope.get("project_name") or r.get("project_name")))
        said = (
            ("comment edited" if edited else "comment")
            + (f" by {author}" if author else "")
            + (f", mentioning {', '.join(named)}" if named else "")
        )
        return {
            "id": f"{uid}:{version}",
            "t": version,
            "source": "jira",
            "type": "comment.edited" if edited else "comment",
            "title": f"{key}: {said}"[:TITLE_MAX],
            "summary": text[:SUMMARY_MAX],
            "refs": refs,
            "people": ([by] if by else []) + asked,
        }
    if kind == "change":
        return _change(envelope, uid, r, people, instance, at)
    return None


def _change_refs(envelope: dict, uid: str, r: dict, key: str) -> list[dict]:
    """A change's refs: itself, its issue (labelled by its current summary) and its project."""
    refs = [{"uid": uid}]
    if r.get("issue_uid"):
        refs.append(_ref(r["issue_uid"], _issue_label(key, envelope.get("issue_summary"))))
    project = _project_uid(uid, r, key)
    if project:
        refs.append(_ref(project, envelope.get("project_name") or r.get("project_name")))
    return refs


def _moved(
    envelope: dict, uid: str, r: dict, people: dict, instance: str, at: str | None
) -> dict | None:
    """A status change as an event: what it moved to, from what, and who moved it."""
    to = (r.get("to_value") or "").strip()
    if not to:
        return None
    key = r.get("issue_key") or r.get("key") or ""
    was = (r.get("from_value") or "").strip()
    by = _person("by", r["author_uid"], people, instance) if r.get("author_uid") else None
    did = f"moved to {to}" + (f" (was {was})" if was else "")
    return {
        "id": uid,
        "t": r.get("created_at") or at,
        "source": "jira",
        "type": "issue.moved",
        "title": f"{key}: {did}"[:TITLE_MAX],
        "summary": f"{key} {did}" + (f", by {_named(by)}" if by else ""),
        "refs": _change_refs(envelope, uid, r, key),
        "people": [by] if by else [],
    }


def _named(person: dict) -> str:
    return person.get("name") or person.get("email") or "someone"


def _change(
    envelope: dict, uid: str, r: dict, people: dict, instance: str, at: str | None
) -> dict | None:
    """A reassignment or a status change as an event; a change to any other field makes none."""
    if envelope.get("deleted") or r.get("field") not in ("assignee", "status"):
        return None
    if r.get("field") == "status":
        return _moved(envelope, uid, r, people, instance, at)
    key = r.get("issue_key") or r.get("key") or ""
    to = _person("assignee", r["to_uid"], people, instance) if r.get("to_uid") else None
    was = _person("previous", r["from_uid"], people, instance) if r.get("from_uid") else None
    by = _person("by", r["author_uid"], people, instance) if r.get("author_uid") else None
    did = (f"assigned to {_named(to)}" if to else "unassigned") + (
        f" (was {_named(was)})" if was else ""
    )
    return {
        "id": uid,
        "t": r.get("created_at") or at,
        "source": "jira",
        "type": "issue.assigned" if to else "issue.unassigned",
        "title": f"{key}: {did}"[:TITLE_MAX],
        "summary": f"{key} {did}" + (f", by {_named(by)}" if by else ""),
        "refs": _change_refs(envelope, uid, r, key),
        "people": [p for p in (to, was, by) if p],
    }
