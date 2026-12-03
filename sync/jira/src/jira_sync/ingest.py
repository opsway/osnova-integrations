"""Read Jira, diff it against what was last published, announce the difference.

The diff is the source's projection against a digest of what was last
published (`state`). Until Mycelium was retired that digest was the
graph's `mirror_digest`; it is now this sync's own, in the same shape, written
only after a publish is confirmed. There is still no cursor: the digest holds
the source's own version of each record, so a record that failed to publish
shows up as a difference again on the next run.

Jira differs from Odoo in one way that matters here. Odoo hands every model a
`write_date`; a Jira **project** has no modification timestamp at all. So a
project's version is a digest of the fields this sync stores — which is the
honest definition anyway: the question a diff asks is "is what I hold still what
the source says", and for a record with no clock that is the only way to ask it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from . import reconcile
from .config import Settings
from .jira import JiraClient, JiraError
from .models import Account, Change, Comment, Envelope, Issue, Project, field_of, opt_str
from .state import LABELS, DigestState, as_digest
from .text import adf_mentions, adf_text, clean

log = structlog.get_logger("jira_sync.ingest")

READER_VERSION = "jira-sync/0.1.0"

# The fields fetched for an issue. Narrow on purpose (see models): no
# description, no comments, no attachments — prose with a home in Jira.
ISSUE_FIELDS = [
    "summary", "status", "issuetype", "priority", "created", "updated",
    "resolutiondate", "assignee", "reporter", "project", "labels", "parent",
    "issuelinks",
    # Published for the topic's subscribers (a due date moving is news to Mind).
    "duedate",
    # Comments ride along with their issue rather than being projected
    # separately, because Jira bumps an issue's `updated` when a comment is
    # added, edited or removed. So an issue whose discussion changed is already
    # stale by the diff, and its comments arrive in the same response. The cost
    # is that the body is transferred and discarded — Jira has no way to ask for
    # comment metadata alone.
    "comment",
    # No `description`: it was fetched only to be embedded for the graph's
    # search, and nothing reads a vector now that the graph is retired.
]

# The changelog fields published as changes. Jira's own field ids.
CHANGE_FIELDS = ("assignee", "status")
# The fields whose ends are accounts: the rest move between values, named as Jira shows them.
ACCOUNT_FIELDS = ("assignee",)

# What the cheap projection pass asks for. One field per issue is what makes
# asking about every issue every night affordable.
VERSION_FIELDS = ["updated"]


def to_project(s: Settings, row: dict) -> Project:
    lead = row.get("lead") if isinstance(row.get("lead"), dict) else {}
    cat = row.get("projectCategory")
    return Project(
        uid=s.uid("project", str(row["key"])),
        jira_id=str(row["id"]),
        key=str(row["key"]),
        site=s.jira_site,
        name=str(row.get("name") or row["key"]),
        version=project_version(row),
        project_type=opt_str(row.get("projectTypeKey")),
        category=opt_str(cat.get("name")) if isinstance(cat, dict) else None,
        lead_account_id=opt_str(lead.get("accountId")),
        lead_email=opt_str(lead.get("emailAddress")),
        lead_name=opt_str(lead.get("displayName")),
    )


def to_account(s: Settings, node: dict) -> Account | None:
    """One Jira actor, from any place Jira embeds one.

    The same shape appears as an assignee, a reporter, a comment author and a
    project lead, so it is read once here rather than four times badly.
    """
    account_id = opt_str(node.get("accountId"))
    if not account_id:
        # Anonymous, or a field Jira redacted. There is nothing addressable to
        # write, and inventing a uid would fork the actor on the next run.
        return None
    return Account(
        uid=s.uid("account", account_id),
        jira_id=account_id,
        key=account_id,
        site=s.jira_site,
        # `name` on the node, so every generic query that reads `name` finds
        # something human. Falls back to the id rather than being empty.
        display_name=opt_str(node.get("displayName")) or account_id,
        email=opt_str(node.get("emailAddress")),
        account_type=opt_str(node.get("accountType")),
        active=bool(node.get("active", True)),
    )


def accounts_in(s: Settings, row: dict) -> list[Account]:
    """Every actor mentioned by one issue payload, including its comments."""
    f = row.get("fields") or {}
    nodes = [f.get("assignee"), f.get("reporter")]
    nodes += [cm.get("author") for cm in ((f.get("comment") or {}).get("comments") or [])]
    nodes += [cm.get("updateAuthor") for cm in ((f.get("comment") or {}).get("comments") or [])]
    out = {}
    for node in nodes:
        if isinstance(node, dict):
            acct = to_account(s, node)
            if acct:
                out[acct.uid] = acct
    return list(out.values())


def people_of(accounts: dict[str, Account], *uids: str | None) -> dict[str, dict[str, str]] | None:
    """The `people` an envelope carries: each known actor uid's name and email.

    A name that is only the account id (`to_account`'s fallback) is no name, and an
    email Jira hides is simply absent: an actor with neither is left out.
    """
    out = {}
    for uid in uids:
        acct = accounts.get(uid) if uid else None
        if not acct:
            continue
        name = acct.display_name if acct.display_name != acct.key else None
        known = {k: v for k, v in (("name", name), ("email", acct.email)) if v}
        if known:
            out[uid] = known
    return out or None


# The most of a comment's text published; OSNOVA's Mind takes up to 200,000
# characters of an event's text and summarizes it itself.
COMMENT_TEXT_MAX = 200_000


def comment_text(c: Comment, body: str) -> str | None:
    """What a comment says, for the topic.

    A restricted comment's text is not everyone's to read, so it is never
    published; its existence still is, as before.
    """
    if c.restricted:
        return None
    text = clean(body or "")
    return text[:COMMENT_TEXT_MAX] or None


def to_comments(s: Settings, issue_key: str, raw: list[dict]) -> list[Comment]:
    """The comments on one issue, as records. The body is dropped here; only the
    accounts it mentions are kept."""
    issue_uid = s.uid("issue", issue_key)
    out = []
    for c in raw:
        cid = str(c.get("id") or "")
        if not cid:
            continue
        author = c.get("author") if isinstance(c.get("author"), dict) else {}
        restricted = bool(c.get("jsdPublic") is False or c.get("visibility"))
        out.append(Comment(
            # The issue key is inside the uid, not only a property. It is what
            # lets a refetched issue work out which of its comments the state
            # still holds and Jira no longer has — a deletion Jira announces
            # nowhere else. A uid of the bare comment id would make that
            # question unanswerable without reading every node's properties.
            uid=s.uid("comment", f"{issue_key}:{cid}"),
            jira_id=cid,
            key=issue_key,
            site=s.jira_site,
            issue_key=issue_key,
            issue_uid=issue_uid,
            created_at=_ts(c.get("created")),
            updated_at=_ts(c.get("updated")),
            author_account_id=opt_str(author.get("accountId")),
            author_email=opt_str(author.get("emailAddress")),
            author_name=opt_str(author.get("displayName")),
            author_uid=_account_uid(s, author),
            restricted=restricted,
            mentioned_uids=[] if restricted else
            [s.uid("account", a) for a in adf_mentions(c.get("body"))],
        ))
    return out


def comment_payload(row: dict) -> tuple[list[dict], bool]:
    """The inline comments on a search result, and whether Jira truncated them.

    Jira returns the first page with the issue and reports `total`. Almost every
    issue fits, so the common case costs nothing; the caller fetches the tail
    only for the few that do not.
    """
    node = (row.get("fields") or {}).get("comment") or {}
    got = node.get("comments") or []
    total = int(node.get("total") or len(got))
    return got, total > len(got)


def changelog_payload(row: dict) -> tuple[list[dict], int]:
    """The histories a search embedded (`expand=changelog`), and how many there are.

    Jira embeds at most a page, and a long-lived issue has more: the caller asks
    for the latest page only when `total` says some were left out.
    """
    node = row.get("changelog") or {}
    got = node.get("histories") or []
    return got, int(node.get("total") or len(got))


def to_changes(s: Settings, issue_key: str, histories: list[dict],
               after: str) -> tuple[list[Change], dict[str, str]]:
    """The changes to `CHANGE_FIELDS` made after `after` (a version), oldest first,
    and the name the changelog gives each account it moved between. A reassignment
    moves between accounts (`from_uid`, `to_uid`); a status change between statuses,
    named as Jira shows them (`from_value`, `to_value`).

    `after` is the issue's version when it was last published: anything at or
    before it was already part of the state Mind was told, and anything after it
    is what happened since. A history Jira gives no id is skipped, since its uid
    would change between runs.
    """
    out: list[Change] = []
    names: dict[str, str] = {}
    for h in sorted(histories, key=lambda h: reconcile.version(h.get("created")) or ""):
        hid = str(h.get("id") or "")
        at = reconcile.version(h.get("created"))
        if not hid or not at or at <= after:
            continue
        author = h.get("author") if isinstance(h.get("author"), dict) else {}
        for item in h.get("items") or []:
            field = item.get("fieldId") or item.get("field")
            if field not in CHANGE_FIELDS:
                continue
            ends: dict[str, str | None] = {"from": None, "to": None}
            values: dict[str, str | None] = {"from": None, "to": None}
            for end in ("from", "to"):
                name = opt_str(item.get(f"{end}String"))
                if field not in ACCOUNT_FIELDS:
                    values[end] = name
                    continue
                account_id = opt_str(item.get(end))
                ends[end] = s.uid("account", account_id) if account_id else None
                if ends[end] and name:
                    names[ends[end]] = name
            out.append(Change(
                uid=s.uid("change", f"{issue_key}:{hid}:{field}"),
                jira_id=hid,
                key=issue_key,
                site=s.jira_site,
                created_at=_ts(h.get("created")),
                issue_key=issue_key,
                issue_uid=s.uid("issue", issue_key),
                field=field,
                author_uid=_account_uid(s, author),
                from_uid=ends["from"],
                to_uid=ends["to"],
                from_value=values["from"],
                to_value=values["to"],
            ))
    return out, names


# Jira link type -> the relation it becomes. Deliberately short.
#
# `Blocks` is the only link with direction and real meaning — "what is blocking
# this" is a question people ask — and `Relates` is the weakest but commonest, so
# it earns a type by volume. `Mention` is generated from text and states nothing
# a person decided; `Cloners` and `Duplicate` are rare, which is not enough
# vocabulary to be worth carrying.
LINK_RELATIONS = {"Blocks": "BLOCKS", "Relates": "RELATES_TO"}


def outward_links(s: Settings, row: dict) -> dict[str, list[str]]:
    """The links this issue owns the outward side of, as uids.

    Jira stores every link on both issues: once with an `outwardIssue` and once
    with an `inwardIssue`. Reading both would write each edge twice and, for a
    directional type like Blocks, in both directions — so only the outward half
    is taken and each link is written exactly once, from the end that Jira says
    is the subject.
    """
    out: dict[str, list[str]] = {}
    for link in ((row.get("fields") or {}).get("issuelinks") or []):
        other = link.get("outwardIssue")
        if not isinstance(other, dict) or not other.get("key"):
            continue
        name = ((link.get("type") or {}) or {}).get("name")
        rel = LINK_RELATIONS.get(name)
        if not rel:
            continue
        out.setdefault(rel, []).append(s.uid("issue", str(other["key"])))
    return out


def to_issue(s: Settings, row: dict) -> Issue:
    f = row.get("fields") or {}
    project = f.get("project") if isinstance(f.get("project"), dict) else {}
    parent = f.get("parent") if isinstance(f.get("parent"), dict) else {}
    status_node = f.get("status") if isinstance(f.get("status"), dict) else {}
    category = status_node.get("statusCategory") if isinstance(status_node, dict) else None

    project_key = opt_str(project.get("key"))
    return Issue(
        uid=s.uid("issue", str(row["key"])),
        jira_id=str(row["id"]),
        key=str(row["key"]),
        site=s.jira_site,
        summary=str(f.get("summary") or row["key"]),
        status=field_of(f, "status"),
        status_category=opt_str(category.get("name")) if isinstance(category, dict) else None,
        issue_type=field_of(f, "issuetype"),
        priority=field_of(f, "priority"),
        created_at=_ts(f.get("created")),
        updated_at=_ts(f.get("updated")),
        resolved_at=_ts(f.get("resolutiondate")),
        project_key=project_key,
        project_uid=s.uid("project", project_key) if project_key else None,
        parent_key=opt_str(parent.get("key")),
        parent_uid=(s.uid("issue", str(parent["key"]))
                    if isinstance(parent, dict) and parent.get("key") else None),
        blocks=outward_links(s, row).get("BLOCKS", []),
        relates_to=outward_links(s, row).get("RELATES_TO", []),
        labels=[str(x) for x in (f.get("labels") or [])],
        due_date=opt_str(f.get("duedate")),
        assignee_uid=_account_uid(s, f.get("assignee")),
        reporter_uid=_account_uid(s, f.get("reporter")),
    )


def _account_uid(s: Settings, node: object) -> str | None:
    """The uid of the Account an actor field points at, if it names one."""
    if isinstance(node, dict):
        account_id = opt_str(node.get("accountId"))
        if account_id:
            return s.uid("account", account_id)
    return None


def _ts(value: object) -> datetime | None:
    """Jira's `2026-08-16T14:37:57.123+0000` into a real datetime."""
    text = reconcile.version(value)
    return datetime.fromisoformat(text).replace(tzinfo=UTC) if text else None


def project_version(row: dict) -> str:
    """A digest of exactly the fields this sync stores for a project.

    Deliberately not a hash of the whole API response: Jira adds avatar URLs with
    rotating query strings and per-request `self` links, and hashing those would
    mark every project changed on every run.
    """
    lead = row.get("lead") if isinstance(row.get("lead"), dict) else {}
    cat = row.get("projectCategory")
    material = json.dumps([
        str(row.get("id")), str(row.get("key")), row.get("name"),
        row.get("projectTypeKey"),
        cat.get("name") if isinstance(cat, dict) else None,
        lead.get("accountId"), lead.get("emailAddress"), lead.get("displayName"),
    ], sort_keys=True, default=str)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def jql_for(keys: list[str], extra: str = "") -> str:
    """The scope of one search, as JQL.

    Always bounded by an explicit project list, and not as a nicety: Jira Cloud
    refuses an unbounded query on this endpoint outright —

        400: Unbounded JQL queries are not allowed here.
             Please add a search restriction to your query.

    so `ORDER BY key ASC` alone, which reads like "everything", is a run that
    fails rather than a run that is slow. The project list is the right bound
    anyway: it makes the issue pass cover exactly the projects the project pass
    read, so an issue can never arrive pointing at a project this run did not
    read.

    Ordered by key so paging is stable — the token-paginated endpoint gives no
    total and no offset, and an unordered scan over a moving result set can
    return one issue twice and miss another.
    """
    if not keys:
        raise ValueError("a Jira search must name at least one project — Jira refuses "
                         "an unbounded query, and an empty scope is not 'everything'")
    quoted = ", ".join(f'"{k}"' for k in sorted(keys))
    where = f"project IN ({quoted})"
    if extra:
        where = f"{where} AND {extra}"
    return f"{where} ORDER BY key ASC"


# Jira's JQL has a practical length ceiling, and a query that exceeds it fails
# the whole run rather than a batch of it. Fifty keys is far inside it.
PROJECTS_PER_QUERY = 50


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def resync_targets(settings: Settings, raw: str) -> dict[str, list[tuple[str, str]]]:
    """Parse `RESYNC_UIDS` into the shape the diff produces.

    Jira uids carry their kind — `jira:{site}:issue:AC-1` — so unlike Odoo there
    is no ambiguity to resolve: the kind is stated and the key is the key. The
    site is carried too, because two tenants can hold the same key.

    A uid naming a site this job does not read is refused rather than guessed at:
    the alternative is asking one tenant for another's issue and reporting the
    404 as a deletion.
    """
    slugs = settings.site_slugs
    out: dict[str, list[tuple[str, str]]] = {}
    for uid in (u.strip() for u in raw.split(",") if u.strip()):
        parts = uid.split(":", 3)
        if len(parts) != 4 or parts[0] != "jira":
            log.warning("ignoring an unparseable uid", uid=uid)
            continue
        _, site, kind, key = parts
        if site not in slugs:
            log.warning("ignoring a uid from a site this job does not read",
                        uid=uid, reads=sorted(slugs))
            continue
        if kind not in ("issue", "project") or not key:
            log.warning("ignoring an unparseable uid", uid=uid)
            continue
        out.setdefault(kind, []).append((site, key))
    return out




def baseline_digest(source: dict[str, tuple[str, str, str | None]],
                    cutoff: datetime) -> list[dict[str, Any]]:
    """What to diff against on the first run with no state.

    Nothing remembered would make every record in the lane news, and Mind would
    hear about every issue at once. So the lane is remembered as it stands —
    except the issues updated since `cutoff`, which are left out so the diff
    finds them stale and publishes them. That covers the changes made between
    the last run that diffed against the graph and this one; an issue published
    twice is one event in Mind, which keys it by a digest of what it says.

    Projects are always remembered: their version is a digest with no clock, and
    they make no Mind event. Comments are not projected, so none are remembered
    until their issue is next fetched.
    """
    since = cutoff.astimezone(UTC).replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")
    rows = []
    for uid, (kind, _key, ver) in source.items():
        if kind == "issue" and (ver is None or ver >= since):
            continue
        rows.append({"uid": uid, "label": LABELS.get(kind, ""), "version": ver,
                     "deleted": False})
    return rows


def remembered(digest: list[dict[str, Any]],
               source: dict[str, tuple[str, str, str | None]],
               published: list[Envelope]) -> dict[str, dict[str, Any]]:
    """The state after a run whose every envelope was published.

    The digest the run diffed against, moved forward by exactly what was
    published: a stale project or issue takes the source's version, a comment
    seen is remembered, a deletion is kept as a tombstone so it is not
    announced again. Accounts are not remembered: they are never diffed.
    """
    rows = {r["uid"]: {"label": r.get("label", ""), "version": r.get("version"),
                       "deleted": bool(r.get("deleted"))} for r in digest}
    for env in published:
        label = LABELS.get(env.kind)
        if label is None:
            continue
        if env.deleted:
            held = rows.get(env.uid, {})
            rows[env.uid] = {"label": held.get("label") or label,
                             "version": held.get("version"), "deleted": True}
            continue
        held_source = source.get(env.uid)
        rows[env.uid] = {"label": label,
                         "version": held_source[2] if held_source else None,
                         "deleted": False}
    return rows


async def run(
    settings: Settings,
    state: DigestState,
    publish: Any | None = None,
) -> dict[str, int]:
    """One reconciliation: work out what differs since the last run, announce it.

    The topic is published first and the state saved second, deliberately. If
    the publish fails, nothing is remembered and the next run finds the same
    differences; if the save fails, the next run publishes the same envelopes
    again, which Mind keys to the same events. The other order would remember
    changes nobody was told about, and nothing would ever correct it.
    """
    settings.require_credentials()
    counts: dict[str, int] = {}

    held = state.load()
    first_run = held is None
    digest = [] if first_run else as_digest(held)
    want_comments = "comment" in settings.read_order
    source: dict[str, tuple[str, str, str | None]] = {}
    # Projects arrive complete from the cheap call, so they are kept rather than
    # asked for twice. Issues are not: their projection is one field.
    # Keyed by `(site, key)`: two tenants can each hold a project called ODOO.
    project_rows: dict[tuple[str, str], dict] = {}
    # The tenants this run actually reached. What bounds deletion — a record from
    # a site that was not read has had its source consulted about nothing, so it
    # cannot be missing from it. See `reconcile.compare`.
    read_sites: set[str] = set()
    order = settings.read_order

    # --- projections, every site, before any diff ----------------------------
    # The state answers for the whole lane, so the only projection that can
    # safely be compared with it is one covering every tenant the lane holds.
    # Two jobs, one per site, would each see the other's records as deletions.
    for site in settings.sites:
        async with JiraClient(site.url, settings.jira_user,
                              settings.jira_api_key) as client:
            try:
                me = await client.whoami()
            except JiraError as exc:
                # The account is not a member of this tenant, or the token was
                # rejected. Either way this run learned nothing about the site, so
                # it stays out of `read_sites` and none of its records are
                # eligible for deletion. Loud, because a silently skipped tenant
                # looks exactly like a tenant with nothing in it.
                log.error("site unreachable — skipping it, and not diffing it",
                          site=site.jira_site, url=site.url, error=str(exc)[:200])
                counts["site unreachable"] = counts.get("site unreachable", 0) + 1
                continue
            read_sites.add(site.jira_site)
            log.info("authenticated", account=me.get("displayName"),
                     site=site.jira_site)

            # Projects are read even when only issues are being synced: every
            # issue search has to name its projects (Jira refuses an unbounded
            # query), so the project list is the scope, not just one of the
            # things in it.
            site_scope: list[str] = []
            for row in await client.projects(settings.project_keys or None,
                                             batch_size=settings.batch_size):
                key = str(row["key"])
                project_rows[(site.jira_site, key)] = row
                site_scope.append(key)
                if "project" in order:
                    source[site.uid("project", key)] = (
                        "project", key, project_version(row))
            site_scope.sort()
            log.info("scope", site=site.jira_site, projects=len(site_scope))

            if "issue" in order and site_scope:
                for batch in _chunks(site_scope, PROJECTS_PER_QUERY):
                    heads = await client.search(jql_for(batch), VERSION_FIELDS,
                                                batch_size=settings.batch_size)
                    for row in heads:
                        key = str(row["key"])
                        source[site.uid("issue", key)] = (
                            "issue", key,
                            reconcile.version((row.get("fields") or {}).get("updated")),
                        )

    if not read_sites:
        # Every tenant failed. Refusing rather than proceeding: an empty
        # projection against a full lane is a request to delete everything.
        raise JiraError(
            f"none of {len(settings.sites)} configured sites could be read — "
            "nothing has been diffed or published. Check JIRA_USER/JIRA_API_KEY "
            "and that the account is a member of each site.")

    if first_run:
        cutoff = datetime.now(UTC) - timedelta(minutes=settings.baseline_lookback_minutes)
        digest = baseline_digest(source, cutoff)
        log.warning("no state yet — remembering the lane as it stands, publishing only "
                    "what moved since the cutoff", cutoff=cutoff.isoformat(),
                    remembered=len(digest), source=len(source))
        counts["baseline"] = len(digest)

    log.info("projections", source=len(source), state=len(digest),
             sites=sorted(read_sites))
    # Only the live comment uids, so the per-issue deletion check below is a set
    # lookup rather than a scan of the whole lane for every issue.
    held_comments = {r["uid"] for r in digest if r.get("label") == "Comment"
                     and not r.get("deleted")} if want_comments else set()
    # Each live issue's version when it was last published: its changelog after
    # that is what has happened since. An issue not held has none.
    held_issues = {r["uid"]: r["version"] for r in digest if r.get("label") == "Issue"
                   and not r.get("deleted") and r.get("version")}

    diff = reconcile.compare(source, digest, sites=read_sites)
    if settings.resync_uids:
        targets = resync_targets(settings, settings.resync_uids)
        diff.stale = targets
        diff.gone = []
        diff.unchanged = 0
        log.info("targeted resync", records=sum(len(v) for v in targets.values()),
                 kinds=sorted(targets))
    elif settings.full:
        # Everything, in the shape compare() would have produced — including
        # the site, which the uid already carries.
        diff.stale = {}
        for uid, (kind, key, _) in source.items():
            diff.stale.setdefault(kind, []).append((uid.split(":")[1], key))
        diff.unchanged = 0
        log.info("full pass — the diff is bypassed",
                 records=sum(len(v) for v in diff.stale.values()))
    if diff.is_empty():
        log.info("nothing changed")
        if first_run and publish is not None:
            state.save(remembered(digest, source, []))
        return {"unchanged": diff.unchanged, **counts}

    envelopes: list[Envelope] = []
    now = datetime.now(UTC)
    # One envelope per actor per run, however many issues mention them.
    seen_accounts: set[str] = set()

    # --- the full records, per site, for the differing keys only -------------
    # A second loop rather than one pass, because the diff in between needs every
    # site's projection. Re-opening a client per site is an httpx session, which
    # is free next to the reads it is about to make.
    for site in settings.sites:
        if site.jira_site not in read_sites:
            continue
        site_projects = [k for s_, k in diff.stale.get("project", [])
                         if s_ == site.jira_site]
        site_issues = [k for s_, k in diff.stale.get("issue", []) if s_ == site.jira_site]
        if not site_projects and not site_issues:
            continue
        async with JiraClient(site.url, settings.jira_user,
                              settings.jira_api_key) as client:
            for key in sorted(site_projects):
                record = to_project(site, project_rows[(site.jira_site, key)])
                envelopes.append(Envelope(
                    instance=site.jira_site, kind="project", uid=record.uid,
                    observed_at=now, reader_version=READER_VERSION,
                    record=record.model_dump(mode="json"),
                ))
                counts["project"] = counts.get("project", 0) + 1

            stale_issues = sorted(site_issues)
            # `key IN (...)` has a practical ceiling on JQL length, and a 400 from a
            # too-long query would fail the whole run rather than a batch of it.
            for batch in _chunks(stale_issues, 100):
                keys = ", ".join(f'"{k}"' for k in batch)
                rows = await client.search(f"key IN ({keys}) ORDER BY key ASC", ISSUE_FIELDS,
                                           batch_size=settings.batch_size,
                                           expand="changelog")
                for row in rows:
                    # Every actor this issue names, for its envelopes' `people`.
                    known = {a.uid: a for a in accounts_in(site, row)}
                    for acct in known.values():
                        if acct.uid in seen_accounts:
                            continue
                        seen_accounts.add(acct.uid)
                        envelopes.append(Envelope(
                            instance=site.jira_site, kind="account", uid=acct.uid,
                            observed_at=now, reader_version=READER_VERSION,
                            record=acct.model_dump(mode="json"),
                        ))
                        counts["account"] = counts.get("account", 0) + 1

                    record = issue = to_issue(site, row)
                    envelopes.append(Envelope(
                        instance=site.jira_site, kind="issue", uid=record.uid,
                        observed_at=now, reader_version=READER_VERSION,
                        record=record.model_dump(mode="json"),
                        people=people_of(known, issue.assignee_uid, issue.reporter_uid),
                    ))
                    counts["issue"] = counts.get("issue", 0) + 1

                    # Nothing can have happened since unless the issue moved since: a
                    # full pass refetches everything, and must not read every changelog.
                    after = held_issues.get(record.uid)
                    moved = reconcile.version((row.get("fields") or {}).get("updated"))
                    if after and moved and moved > after:
                        histories, total = changelog_payload(row)
                        if total > len(histories):
                            histories = await client.changelog(str(row["key"]), total)
                        for h in histories:
                            acct = (to_account(site, h["author"])
                                    if isinstance(h.get("author"), dict) else None)
                            if acct:
                                known.setdefault(acct.uid, acct)
                        changes, names = to_changes(site, str(row["key"]), histories, after)
                        for ch in changes:
                            people = people_of(known, ch.author_uid, ch.from_uid, ch.to_uid) or {}
                            for end in (ch.from_uid, ch.to_uid):
                                if end and end not in people and names.get(end):
                                    people[end] = {"name": names[end]}
                            envelopes.append(Envelope(
                                instance=site.jira_site, kind="change", uid=ch.uid,
                                observed_at=now, reader_version=READER_VERSION,
                                record=ch.model_dump(mode="json"),
                                issue_summary=issue.summary or None,
                                issue_labels=issue.labels or None,
                                people=people or None,
                            ))
                            counts["change"] = counts.get("change", 0) + 1

                    if not want_comments:
                        continue
                    raw, truncated = comment_payload(row)
                    if truncated:
                        raw = await client.comments(str(row["key"]),
                                                    batch_size=settings.batch_size)
                    seen_here = set()
                    bodies = {str(c.get("id")): adf_text(c.get("body")) for c in raw}
                    # Comments fetched past the search's page carry authors it didn't.
                    for cm in raw:
                        acct = (to_account(site, cm["author"])
                                if isinstance(cm.get("author"), dict) else None)
                        if acct:
                            known.setdefault(acct.uid, acct)
                    adf = {str(c.get("id")): c.get("body") for c in raw}
                    for c in to_comments(site, str(row["key"]), raw):
                        seen_here.add(c.uid)
                        people = people_of(known, c.author_uid, *c.mentioned_uids) or {}
                        # An account nothing else names goes by this comment's own mention
                        # of it (a restricted comment has none: `mentioned_uids` is empty).
                        named = adf_mentions(adf.get(c.jira_id)) if c.mentioned_uids else {}
                        for a, name in named.items():
                            uid = site.uid("account", a)
                            if name and uid in c.mentioned_uids and uid not in people:
                                people[uid] = {"name": name}
                        envelopes.append(Envelope(
                            instance=site.jira_site, kind="comment", uid=c.uid,
                            observed_at=now, reader_version=READER_VERSION,
                            record=c.model_dump(mode="json"),
                            text=comment_text(c, bodies.get(c.jira_id, "")),
                            issue_summary=issue.summary or None,
                            issue_labels=issue.labels or None,
                            people=people or None,
                        ))
                        counts["comment"] = counts.get("comment", 0) + 1

                    # A deleted comment is the one change Jira announces nowhere:
                    # the issue's `updated` moves, but nothing says which comment
                    # went. The state holds the previous set, so the difference is
                    # computable — and only here, for an issue actually refetched.
                    prefix = site.uid("comment", f"{row['key']}:")
                    for uid in held_comments:
                        if uid.startswith(prefix) and uid not in seen_here:
                            envelopes.append(Envelope(
                                instance=site.jira_site, kind="comment", uid=uid,
                                deleted=True, observed_at=now,
                                reader_version=READER_VERSION, record={},
                            ))
                            counts["comment gone"] = counts.get("comment gone", 0) + 1

    for uid in diff.gone:
        label = diff.labels.get(uid, "")
        kind = {"Issue": "issue", "Comment": "comment"}.get(label, "project")
        envelopes.append(Envelope(
            # From the uid, not from a "current" site — with several tenants in
            # one run there is no such thing.
            instance=uid.split(":")[1], kind=kind, uid=uid, deleted=True,
            observed_at=datetime.now(UTC), reader_version=READER_VERSION, record={},
        ))
        counts["gone"] = counts.get("gone", 0) + 1

    if publish is None:
        log.info("dry run — nothing published or remembered",
                 would_publish=len(envelopes), gone=len(diff.gone))
        return counts

    for env in envelopes:
        await publish(env)
    # The last partial chunk. Without this the tail of a run is published but
    # unconfirmed, which looks identical to success right up until it isn't.
    flush = getattr(getattr(publish, "__self__", None), "flush", None)
    if flush:
        flush()
    log.info("published", changes=len(envelopes))

    state.save(remembered(digest, source, envelopes))
    return counts
