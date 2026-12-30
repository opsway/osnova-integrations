"""readers/github's deliveries (`github-ingested`) as OSNOVA events.

The reader publishes every webhook delivery as GitHub sent it, with `people` (login → work
address and name) and, for a finished workflow run, `ci` (how the run before it ended, and the
last green run). What is news is decided here:

  push                one event per push of new commits to a branch: who, how many, their subjects;
                      a push to a branch with an open pull request is that pull request's
                      episode, and a push whose branch got a pull request after it is left to
                      that pull request's event (OSNOVA-90, below)
  pull_request        opened (listing its commits), reopened, ready for review, review requested,
                      assigned, merged, closed
  pull_request_review submitted (a bare "commented" with no text is no news)
  pull_request_review_comment, issue_comment
                      a comment, created or edited, with its text
  issues              opened, reopened, assigned, closed; one opened with the label `security` is a
                      `security-alert` (below)
  dependabot_alert    a high or critical one created, reopened or reintroduced (`security-alert`),
                      fixed or dismissed (`security-alert.fixed`, `security-alert.dismissed`)
  workflow_run        a failure on the default branch or a pull request's branch, and the run that
                      turns it green again; every failure of one red stretch is one Mind episode,
                      named by the last green run before it. Of a workflow the deployment names
                      (`GREEN_WORKFLOWS`), every other green run there too (`ci.succeeded`)
  release             published
  repository          created, deleted, archived, unarchived, renamed, transferred, made public
                      or private

and nothing else. Dropped as noise, a bot being an earlier decision's rule:

  - a pull request, issue, review, release or repository change a bot sent, and any event on a
    pull request a bot opened (Dependabot's, end to end); a comment a bot wrote, but the one App
    the deployment names (`COMMENTING_APP`: osnova-deployment's "Live since …"). An issue with
    the label `security` goes whoever sent it: a workflow opens and closes them
  - a push a bot sent with only bots' commits in it; a colleague pushing an agent's commits is
    news, and they are its pusher
  - a push with no distinct commit, and a fork's push of more than 20 commits with none by
    anyone of ours (an upstream sync)
  - a run a bot started on a branch other than the default; a green run that ends nothing, of a
    workflow `GREEN_WORKFLOWS` doesn't name; a run cancelled or skipped

A push and its pull request (OSNOVA-90). readers/github adds `pulls` to a push to a feature
branch (not the default branch, not main/stage/Live): the pull requests whose head is that
branch, as GitHub has them when the push is published. A push that created its branch is
published two minutes late (the reader's hold), so a pull request opened on it in that time is
there. Then:

  - a pull request opened at or after the push (by a person) carries the push's commits in its
    own `pr.opened` event, so the push makes no event: one wake-up, not two;
  - else, an open pull request makes the push its episode (the pull request's uid), so Mind
    takes each later commit as the same memory presented again and lowers it each time.

Without `pulls` (the default branch, or a lookup that failed), a push goes as it always did.
A `pr.opened` whose `commits` couldn't be read goes without its list: the carried push's commits
are then named nowhere in Mind but on GitHub (a lookup failure on both deliveries).

A `security-alert` is what an agent's file names to be woken by every one (OSNOVA's event kinds).
GitHub raises an alert per advisory and lock file, so one release can bring twenty on one package.
They are about one record, the package in its repository
(`github:<host>:package:<repo node id>#<ecosystem>/<name>`), and share an event id for the action,
the day, the severity and whether only development tools use the package: Mind takes the first and
knows the rest by its id. A critical one after a high one, or one in what runs after one in the
tools, is still news.

Uids are sync/github's (`github:<host>:repo:<node id>`, `…:commit:<sha>`,
`…:account:<login>`); a pull request or issue is `github:<host>:pull|issue:<repo node id>#<n>`,
by number, so a comment GitHub delivers as an issue comment meets its pull request. A person is
`email:<instance>:<address>` when the reader knew their work address, or a commit's author
address is on one of the organization's domains (mail, calendar and Grain name people so), else
the account. A cited Jira key is `jira:<site>:issue:<KEY>`, so code meets
its issue. Every event id is the fact's own (a sha, a review, a run attempt, a comment's last
edit), so a redelivery is the same id and Mind keeps one.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import quote

from .email import person_uid

SUMMARY_MAX = 200_000
TITLE_MAX = 300
LABEL_MAX = 200
# What a push lists, and what it refs, at most: a merge can bring hundreds.
COMMITS_SHOWN = 30
JIRA_KEYS_MAX = 10
# More distinct commits than this in a fork's push, none by anyone of ours: an upstream sync.
FORK_SYNC_MIN = 20
# A branch name or team in an event id is cut to this, so the id stays short.
ID_PART_MAX = 100

PR_ACTIONS = ("opened", "reopened", "ready_for_review", "review_requested", "assigned", "closed")
ISSUE_ACTIONS = ("opened", "reopened", "assigned", "closed")
COMMENT_ACTIONS = ("created", "edited")
REPO_ACTIONS = ("created", "deleted", "archived", "unarchived", "renamed", "transferred",
                "publicized", "privatized")
# The events of an agent's kind, and the label that makes an issue one.
SECURITY_ALERT = "security-alert"
SECURITY_LABEL = "security"
# A dependency alert's action, as its event's type and in words. Only the first three wake.
ALERT_ACTIONS = {
    "created": (SECURITY_ALERT, "known flaw in"),
    "reopened": (SECURITY_ALERT, "known flaw, open again, in"),
    "reintroduced": (SECURITY_ALERT, "known flaw, back again, in"),
    "fixed": (f"{SECURITY_ALERT}.fixed", "fixed a known flaw in"),
    "dismissed": (f"{SECURITY_ALERT}.dismissed", "dismissed a known flaw in"),
}
ALERT_SEVERITIES = ("high", "critical")
FAILED = ("failure", "timed_out", "startup_failure")

# GitHub's own `[bot]`, a `-bot` suffix, and automation that follows no
# convention. Conservative on purpose: a false positive hides a colleague's work.
_BOT = re.compile(r"(\[bot\]|-bot)$", re.IGNORECASE)
_AUTOMATION = {"copilot", "claude", "github-actions", "dependabot"}
_NOREPLY = re.compile(r"^\d+\+(?P<login>[^@]+)@users\.noreply\.github\.com$", re.IGNORECASE)
# An issue key as people cite it (OSNOVA-7, LMN2-118). Upper case only, and never one of the
# standards a commit names with the same shape ("UTF-8", "SHA-256", "").
_JIRA_KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-([1-9]\d{0,5})\b")
_NOT_JIRA = {"UTF", "SHA", "ISO", "RFC", "HTTP", "TLS", "SSL", "CVE", "GPT", "PEP", "ADR", "AES",
             "RSA", "WCAG", "ECMA", "EN", "MD", "SHA1", "SHA256", "X509", "CWE", "GHSA", "PR"}


def is_bot(login: str | None, kind: str | None = None, email: str | None = None) -> bool:
    login = (login or "").strip()
    if kind == "Bot" or _BOT.search(login) or login.lower() in _AUTOMATION:
        return True
    noreply = _NOREPLY.match((email or "").strip())
    # The login inside {id}+{login}@users.noreply.github.com: what catches "Copilot Autofix".
    return bool(noreply and (_BOT.search(noreply["login"])
                             or noreply["login"].lower() in _AUTOMATION))


def _bot_author(author: dict) -> bool:
    """A commit's author is automation: by its login, its noreply address, or its name."""
    return (is_bot(author.get("username"), email=author.get("email"))
            or is_bot(author.get("name")))


def _clip(text: str | None, n: int) -> str:
    return (text or "").strip()[:n]


def _subject(message: str | None) -> str:
    return (message or "").strip().split("\n", 1)[0].strip()


def _when(value) -> str | None:
    """An ISO time, from GitHub's ISO strings or the epoch seconds a push payload uses."""
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, UTC).isoformat()
    return value if isinstance(value, str) and value else None


def jira_keys(*texts: str | None) -> list[str]:
    seen: list[str] = []
    for text in texts:
        for prefix, number in _JIRA_KEY.findall(text or ""):
            key = f"{prefix}-{number}"
            if prefix not in _NOT_JIRA and key not in seen:
                seen.append(key)
    return seen[:JIRA_KEYS_MAX]


class _Map:
    """One delivery, with what every event of it needs."""

    def __init__(self, record: dict, instance: str, jira_site: str, domains: tuple[str, ...],
                 commenting_app: str, green_workflows: frozenset[str]):
        self.rec = record
        self.p = record.get("payload") or {}
        self.host = record.get("host") or "github.com"
        self.people = {k.lower(): v for k, v in (record.get("people") or {}).items()}
        self.instance = instance
        self.jira_site = jira_site
        self.domains = domains
        self.commenting_app = commenting_app
        self.green_workflows = green_workflows
        self.repo = self.p.get("repository") or {}
        self.full = self.repo.get("full_name") or ""
        self.sender = self.p.get("sender") or {}

    # -- uids and refs ------------------------------------------------------------------------

    def repo_uid(self) -> str:
        return f"github:{self.host}:repo:{self.repo['node_id']}"

    def numbered_uid(self, kind: str, number) -> str:
        return f"github:{self.host}:{kind}:{self.repo['node_id']}#{number}"

    def repo_ref(self) -> dict:
        return _ref(self.repo_uid(), self.full, self.repo.get("html_url"))

    def jira_refs(self, *texts: str | None) -> list[dict]:
        return [{"uid": f"jira:{self.jira_site}:issue:{k}"} for k in jira_keys(*texts)]

    # -- people -------------------------------------------------------------------------------

    def at_home(self, address: str | None) -> bool:
        address = (address or "").strip().lower()
        return any(address.endswith("@" + d) for d in self.domains)

    def person(self, part: str, login: str | None = None, name: str | None = None,
               email: str | None = None) -> dict | None:
        """A person in the event, by work address when known, else by account."""
        known = self.people.get((login or "").lower()) or {}
        address = known.get("email") or (email.strip().lower() if self.at_home(email) else None)
        name = known.get("name") or (name or "").strip() or login
        if address:
            uid = person_uid(self.instance, address)
        elif login:
            uid = f"github:{self.host}:account:{login.lower()}"
        else:
            return None
        return {**({"name": name} if name else {}), **({"email": address} if address else {}),
                "part": part, "uid": uid}

    def user(self, part: str, user: dict | None) -> dict | None:
        user = user or {}
        return self.person(part, login=user.get("login")) if user.get("login") else None

    def name_of(self, user: dict | None) -> str:
        login = (user or {}).get("login") or ""
        return (self.people.get(login.lower()) or {}).get("name") or login or "someone"

    def from_bot(self) -> bool:
        return is_bot(self.sender.get("login"), self.sender.get("type"))

    def comments(self, user: dict | None) -> bool:
        """Their comments count: a person's, or the App's the deployment names."""
        user = user or {}
        login = user.get("login") or ""
        return login == f"{self.commenting_app}[bot]" or not is_bot(login, user.get("type"))

    def received(self) -> str:
        return self.rec.get("received_at") or datetime.now(UTC).isoformat()


def _ref(uid: str, label: str | None = None, url: str | None = None) -> dict:
    label = (label or "").strip()
    return {"uid": uid, **({"label": label[:LABEL_MAX]} if label else {}),
            **({"url": url} if url else {})}


def _people(*people: dict | None) -> list[dict]:
    """Each person once, in their first part."""
    out: dict[str, dict] = {}
    for p in people:
        if p and p["uid"] not in out:
            out[p["uid"]] = p
    return list(out.values())


def _event(m: _Map, id_: str, t: str | None, type_: str, title: str, summary: str,
           refs: list[dict], people: list[dict], **extra) -> dict:
    return {
        "id": id_,
        "t": t or m.received(),
        "source": "github",
        "type": type_,
        "title": title[:TITLE_MAX],
        "summary": summary[:SUMMARY_MAX],
        "refs": list({r["uid"]: r for r in refs}.values()),
        "people": people,
        **extra,
    }


# -- events --------------------------------------------------------------------------------


def _commit_lines(commits: list[dict], total: int) -> list[str]:
    lines = [f"- {_subject(c.get('message'))} ({(c.get('id') or '')[:7]}, "
             f"{(c.get('author') or {}).get('name') or '?'})" for c in commits[:COMMITS_SHOWN]]
    if total > COMMITS_SHOWN:
        lines.append(f"- … and {total - COMMITS_SHOWN} more")
    return lines


def _commit_refs(m: _Map, commits: list[dict]) -> list[dict]:
    return [_ref(f"github:{m.host}:commit:{c['id'].lower()}", _subject(c.get("message")),
                 c.get("url")) for c in commits[:COMMITS_SHOWN] if c.get("id")]


def _at(value) -> datetime | None:
    when = _when(value)
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")) if when else None
    except ValueError:
        return None


def _branch_pulls(m: _Map) -> tuple[bool, dict | None]:
    """From the reader's `pulls`: whether a pull request opened since this push carries it,
    and the open pull request whose episode this push is otherwise."""
    pulls = m.rec.get("pulls")
    if not isinstance(pulls, list):
        return False, None
    pulls = [p for p in pulls if isinstance(p, dict) and p.get("number")]
    pushed = _at(m.repo.get("pushed_at")) or _at(m.rec.get("received_at"))
    for p in pulls:
        opened, user = _at(p.get("created_at")), p.get("user") or {}
        # A bot's pull request makes no event, so it can't carry the push.
        if (pushed and opened and opened >= pushed
                and not is_bot(user.get("login"), user.get("type"))):
            return True, None
    open_ = sorted((p for p in pulls if p.get("state") == "open"), key=lambda p: p["number"])
    return False, (open_[0] if open_ else None)


def _push(m: _Map) -> dict | None:
    p = m.p
    ref = p.get("ref") or ""
    if not ref.startswith("refs/heads/") or p.get("deleted"):
        return None
    branch = ref.removeprefix("refs/heads/")
    commits = [c for c in p.get("commits") or [] if c.get("distinct", True)]
    if not commits:
        return None
    by_people = [a for a in (c.get("author") or {} for c in commits) if not _bot_author(a)]
    if m.from_bot() and not by_people:
        # A bot pushing its own commits (Dependabot's branches). A colleague pushing an
        # agent's commits is kept: the pusher is the record of who ran it (sync/github G13).
        return None
    authors = [m.person("author", login=a.get("username"), name=a.get("name"),
                        email=a.get("email")) for a in by_people]
    if (m.repo.get("fork") and len(commits) > FORK_SYNC_MIN
            and not any(a and a["uid"].startswith("email:") for a in authors)):
        # A fork pulling its upstream: a bulk of other companies' history, nobody of ours in
        # it. A fork is not filtered for being one: opsway/acme holds a client's real work,
        # some of it by people the directory can't name.
        return None
    carried, pull = _branch_pulls(m)
    if carried:
        # Its pull request's `pr.opened` lists these commits: that event is the news.
        return None
    names = list(dict.fromkeys((c.get("author") or {}).get("name") or "?" for c in commits))
    n = len(commits)
    title = f"{m.full}: {n} commit{'s' if n != 1 else ''} to {branch} by {', '.join(names[:3])}"
    if len(names) > 3:
        title += f" and {len(names) - 3} more"
    if n == 1:
        title += f": {_subject(commits[0].get('message'))}"
    lines = _commit_lines(commits, n)
    extra: dict = {}
    if pull:
        lines += ["", f"Pull request: #{pull['number']} {_clip(pull.get('title'), 200)}".rstrip()]
    if p.get("compare"):
        lines += ["", f"Compare: {p['compare']}"]
    refs = [m.repo_ref()] + _commit_refs(m, commits)
    if pull:
        # The pull request's uid, as its own events ref it: each later commit to it is the same
        # memory presented again, and Mind's habituation lowers it.
        uid = m.numbered_uid("pull", pull["number"])
        extra["episode"] = uid
        refs.append(_ref(uid, f"{m.full}#{pull['number']} {_clip(pull.get('title'), LABEL_MAX)}",
                         pull.get("html_url")))
    refs += m.jira_refs(branch, *(c.get("message") for c in commits))
    pusher = p.get("pusher") or {}
    return _event(
        m, f"{m.repo_uid()}:push:{branch[:ID_PART_MAX]}:{p.get('after', '')}",
        _when(m.repo.get("pushed_at")), "push", title, "\n".join(lines), refs,
        _people(*authors, m.person("by", login=m.sender.get("login") or pusher.get("name"),
                                   email=pusher.get("email"))),
        **extra)


def _pull_ref(m: _Map, pr: dict) -> dict:
    return _ref(m.numbered_uid("pull", pr["number"]),
                f"{m.full}#{pr['number']} {_clip(pr.get('title'), LABEL_MAX)}", pr.get("html_url"))


def _pull_request(m: _Map) -> dict | None:
    action, pr = m.p.get("action"), m.p.get("pull_request") or {}
    if action not in PR_ACTIONS or not pr.get("number") or m.from_bot():
        return None
    if is_bot((pr.get("user") or {}).get("login"), (pr.get("user") or {}).get("type")):
        return None
    kind = "merged" if action == "closed" and pr.get("merged") else action
    by = m.name_of(m.sender)
    target = m.p.get("requested_reviewer") or m.p.get("assignee")
    team = (m.p.get("requested_team") or {}).get("name")
    head, base = (pr.get("head") or {}).get("ref", "?"), (pr.get("base") or {}).get("ref", "?")
    verb = {
        "opened": f"opened by {by}" + (" (draft)" if pr.get("draft") else ""),
        "reopened": f"reopened by {by}",
        "ready_for_review": f"ready for review ({by})",
        "review_requested": f"review requested from {team or m.name_of(target)} by {by}",
        "assigned": f"assigned to {m.name_of(target)} by {by}",
        "merged": f"merged into {base} by {by}",
        "closed": f"closed without merging by {by}",
    }[kind]
    facts = [
        f"Branch: {head} → {base}",
        f"Changes: +{pr['additions']} −{pr['deletions']} in {pr['changed_files']} files"
        if pr.get("changed_files") is not None and pr.get("additions") is not None else "",
        f"Link: {pr.get('html_url')}" if pr.get("html_url") else "",
    ]
    # Its commits (readers/github reads them for `opened`): a new branch's push is left to this
    # event, so what the push would have said is said here.
    commits = [c for c in m.rec.get("commits") or [] if isinstance(c, dict)] \
        if kind == "opened" else []
    body = (pr.get("body") or "").strip() if kind in ("opened", "ready_for_review") else ""
    summary = "\n".join(f for f in facts if f)
    if commits:
        total = max(len(commits), pr.get("commits") or 0)
        summary += "\n\n" + "\n".join([f"Commits ({total}):", *_commit_lines(commits, total)])
    summary += f"\n\n{body}" if body else ""
    who = ((target or {}).get("login") or (m.p.get("requested_team") or {}).get("slug")
           or "-")[:ID_PART_MAX]
    return _event(
        m, f"{m.numbered_uid('pull', pr['number'])}:{kind}:{who}:{pr.get('updated_at', '')}",
        pr.get("merged_at") if kind == "merged" else pr.get("updated_at"),
        f"pr.{kind}", f"{m.full}#{pr['number']} {_clip(pr.get('title'), 200)}: {verb}", summary,
        [_pull_ref(m, pr), m.repo_ref(), *_commit_refs(m, commits),
         *m.jira_refs(pr.get("title"), (pr.get("head") or {}).get("ref"), pr.get("body"),
                      *(c.get("message") for c in commits))],
        _people(m.user("author", pr.get("user")), m.user("by", m.sender),
                m.user("reviewer" if kind == "review_requested" else "assignee", target)))


def _review(m: _Map) -> dict | None:
    review, pr = m.p.get("review") or {}, m.p.get("pull_request") or {}
    if m.p.get("action") != "submitted" or not pr.get("number") or m.from_bot():
        return None
    state = (review.get("state") or "").lower()
    body = (review.get("body") or "").strip()
    if state == "commented" and not body:
        # The wrapper GitHub makes around line comments: each comment is its own event.
        return None
    said = {"approved": "approved", "changes_requested": "changes requested"}.get(state, "reviewed")
    return _event(
        m, f"github:{m.host}:review:{review.get('node_id') or review.get('id')}:{state}",
        review.get("submitted_at"), "pr.review",
        f"{m.full}#{pr['number']} {_clip(pr.get('title'), 200)}: "
        f"{said} by {m.name_of(review.get('user'))}",
        body or said.capitalize() + ".",
        [_pull_ref(m, pr), m.repo_ref()],
        _people(m.user("by", review.get("user")), m.user("author", pr.get("user"))),
    )


def _comment(m: _Map) -> dict | None:
    action, c = m.p.get("action"), m.p.get("comment") or {}
    if action not in COMMENT_ACTIONS or not (c.get("body") or "").strip():
        return None
    if not m.comments(m.sender) or not m.comments(c.get("user")):
        return None
    on_pull = m.rec.get("event") == "pull_request_review_comment"
    item = m.p.get("pull_request") if on_pull else m.p.get("issue")
    if not item or not item.get("number"):
        return None
    kind = "pull" if on_pull or item.get("pull_request") else "issue"
    target = _ref(m.numbered_uid(kind, item["number"]),
                  f"{m.full}#{item['number']} {_clip(item.get('title'), LABEL_MAX)}",
                  item.get("html_url"))
    edited = action == "edited"
    where = f"On {c['path']}:\n" if c.get("path") else ""
    what = "review comment" if on_pull else "comment"
    return _event(
        m, f"github:{m.host}:comment:{c.get('node_id') or c.get('id')}:{c.get('updated_at', '')}",
        c.get("updated_at"), "comment.edited" if edited else "comment",
        f"{m.full}#{item['number']}: {what}{' edited' if edited else ''} "
        f"by {m.name_of(c.get('user'))}",
        where + c["body"].strip(),
        [_ref(f"github:{m.host}:comment:{c.get('node_id') or c.get('id')}", url=c.get("html_url")),
         target, m.repo_ref(), *m.jira_refs(c.get("body"))],
        _people(m.user("by", c.get("user")), m.user("author", item.get("user"))),
    )


def _issue(m: _Map) -> dict | None:
    action, issue = m.p.get("action"), m.p.get("issue") or {}
    security = SECURITY_LABEL in [label.get("name") for label in issue.get("labels") or []]
    if (action not in ISSUE_ACTIONS or not issue.get("number")
            or (m.from_bot() and not security)):
        return None
    by, target = m.name_of(m.sender), m.p.get("assignee")
    verb = {"opened": f"opened by {by}", "reopened": f"reopened by {by}",
            "assigned": f"assigned to {m.name_of(target)} by {by}",
            "closed": f"closed by {by}" + (f" ({issue['state_reason']})"
                                           if issue.get("state_reason") else "")}[action]
    body = (issue.get("body") or "").strip() if action == "opened" else ""
    summary = f"Link: {issue.get('html_url')}" + (f"\n\n{body}" if body else "")
    return _event(
        m, f"{m.numbered_uid('issue', issue['number'])}:{action}:"
           f"{(target or {}).get('login') or '-'}:{issue.get('updated_at', '')}",
        issue.get("updated_at"),
        SECURITY_ALERT if security and action == "opened" else f"issue.{action}",
        f"{m.full}#{issue['number']} {_clip(issue.get('title'), 200)}: {verb}", summary,
        [_ref(m.numbered_uid("issue", issue["number"]),
              f"{m.full}#{issue['number']} {_clip(issue.get('title'), LABEL_MAX)}",
              issue.get("html_url")),
         m.repo_ref(), *m.jira_refs(issue.get("title"), issue.get("body"))],
        _people(m.user("author", issue.get("user")), m.user("by", m.sender),
                m.user("assignee", target)),
    )


def _dependabot_alert(m: _Map) -> dict | None:
    alert = m.p.get("alert") or {}
    flaw, advisory = alert.get("security_vulnerability") or {}, alert.get("security_advisory") or {}
    dependency = alert.get("dependency") or {}
    package = dependency.get("package") or {}
    severity, name = flaw.get("severity"), package.get("name")
    if m.p.get("action") not in ALERT_ACTIONS or severity not in ALERT_SEVERITIES or not name:
        return None
    action, scope, when = m.p["action"], dependency.get("scope"), alert["updated_at"]
    type_, verb = ALERT_ACTIONS[action]
    fixed = (flaw.get("first_patched_version") or {}).get("identifier")
    uid = f"github:{m.host}:package:{m.repo['node_id']}#{package.get('ecosystem')}/{name}"
    open_alerts = (f"{m.repo.get('html_url')}/security/dependabot"
                   f"?q=is%3Aopen+package%3A{quote(name, safe='')}")
    facts = [
        f"Advisory: {_clip(advisory.get('summary'), 300)}",
        f"Severity: {severity}",
        f"Fixed in: {fixed or 'no version yet'}",
        "Used: " + {"development": "only by development and test tools",
                    "runtime": "by what runs"}.get(scope, "GitHub doesn't say where"),
        f"Lock file: {dependency['manifest_path']}" if dependency.get("manifest_path") else "",
        f"Why dismissed: {alert['dismissed_reason']}" if alert.get("dismissed_reason") else "",
        f"Link: https://github.com/advisories/{advisory.get('ghsa_id')}",
        f"All open alerts on this package here (there may be more than this one): {open_alerts}",
    ]
    return _event(
        m, f"{uid}:{action}:{when[:10]}:{severity}:{scope}", when, type_,
        f"{m.full}: {verb} {name} ({severity})", "\n".join(f for f in facts if f),
        [_ref(uid, f"{m.full}: {name}", open_alerts), m.repo_ref()],
        _people(m.user("by", alert.get("dismissed_by"))),
    )


def _workflow_run(m: _Map) -> dict | None:
    run = m.p.get("workflow_run") or {}
    if m.p.get("action") != "completed" or not run.get("id"):
        return None
    branch = run.get("head_branch") or ""
    pulls = [p for p in run.get("pull_requests") or [] if p.get("number")]
    on_default = branch and branch == m.repo.get("default_branch")
    if not on_default and not pulls:
        return None
    actor = run.get("triggering_actor") or run.get("actor") or {}
    if not on_default and is_bot(actor.get("login"), actor.get("type")):
        return None  # a bot's own branch (Dependabot's) going red is the bot's business
    ci = m.rec.get("ci") or {}
    conclusion = run.get("conclusion")
    name = run.get("name") or "a workflow"
    workflow_uid = f"github:{m.host}:workflow:{run.get('workflow_id')}"
    # As GREEN_WORKFLOWS names it: a file's name is one workflow's, its `name:` may be two's.
    workflow_file = f"{m.full}/{(run.get('path') or '').rsplit('/', 1)[-1]}"
    head = run.get("head_commit") or {}
    subject = _subject(head.get("message"))
    extra: dict = {}
    if conclusion in FAILED:
        kind = "ci.failed"
        how = {"timed_out": "timed out", "startup_failure": "failed to start"}.get(conclusion,
                                                                                    "failed")
        title = f"{m.full}: {name} {how} on {branch}" + (f" ({subject})" if subject else "")
        # One red stretch, one episode: named by the last green run before it.
        since = ci.get("last_success_id") or ("long-ago" if ci.get("window_exhausted") else
                                               "unknown")
        extra["episode"] = f"{workflow_uid}@{branch}:after:{since}"[:200]
    elif conclusion == "success" and ci.get("previous_conclusion") in FAILED:
        kind = "ci.recovered"
        title = f"{m.full}: {name} is green again on {branch}" + (f" ({subject})" if subject
                                                                   else "")
    elif conclusion == "success" and workflow_file in m.green_workflows:
        kind = "ci.succeeded"
        title = f"{m.full}: {name} succeeded on {branch}" + (f" ({subject})" if subject else "")
    else:
        return None
    lines = [
        f"Run: {run.get('html_url')}" if run.get("html_url") else "",
        f"Commit: {(run.get('head_sha') or '')[:7]} {subject}".rstrip(),
        f"Triggered by: {m.name_of(actor)} ({run.get('event')})",
        f"Attempt: {run['run_attempt']}" if (run.get("run_attempt") or 1) > 1 else "",
        f"Pull requests: {', '.join('#' + str(p['number']) for p in pulls)}" if pulls else "",
    ]
    refs = [_ref(workflow_uid, f"{m.full} · {name}"), m.repo_ref(),
            _ref(f"github:{m.host}:run:{run['id']}", url=run.get("html_url"))]
    if run.get("head_sha"):
        refs.append(_ref(f"github:{m.host}:commit:{run['head_sha'].lower()}", subject))
    refs += [{"uid": m.numbered_uid("pull", p["number"])} for p in pulls]
    refs += m.jira_refs(branch, head.get("message"))
    author = head.get("author") or {}
    return _event(
        m, f"github:{m.host}:run:{run['id']}:{run.get('run_attempt') or 1}:{conclusion}",
        run.get("updated_at"), kind, title, "\n".join(x for x in lines if x), refs,
        _people(m.user("by", actor),
                m.person("author", name=author.get("name"), email=author.get("email"))),
        **extra,
    )


def _release(m: _Map) -> dict | None:
    rel = m.p.get("release") or {}
    if m.p.get("action") != "published" or not rel.get("node_id") or m.from_bot():
        return None
    name = (rel.get("name") or "").strip() or rel.get("tag_name") or "a release"
    return _event(
        m, f"github:{m.host}:release:{rel['node_id']}:published", rel.get("published_at"),
        "release",
        f"{m.full}: released {name}" + (" (pre-release)" if rel.get("prerelease") else ""),
        f"Tag: {rel.get('tag_name')}\nLink: {rel.get('html_url')}"
        + (f"\n\n{rel['body'].strip()}" if (rel.get("body") or "").strip() else ""),
        [_ref(f"github:{m.host}:release:{rel['node_id']}", name, rel.get("html_url")),
         m.repo_ref()],
        _people(m.user("by", rel.get("author"))),
    )


def _repository(m: _Map) -> dict | None:
    action = m.p.get("action")
    if action not in REPO_ACTIONS or not m.repo.get("node_id") or m.from_bot():
        return None
    by = m.name_of(m.sender)
    old = (((m.p.get("changes") or {}).get("repository") or {}).get("name") or {}).get("from")
    verb = {"created": "created", "deleted": "deleted", "archived": "archived",
            "unarchived": "unarchived", "renamed": f"renamed from {old or '?'}",
            "transferred": "transferred here", "publicized": "made public",
            "privatized": "made private"}[action]
    facts = [(m.repo.get("description") or "").strip(),
             "Private" if m.repo.get("private") else "Public",
             f"Fork of {(m.repo.get('parent') or {}).get('full_name')}"
             if m.repo.get("fork") and m.repo.get("parent") else "",
             f"Link: {m.repo.get('html_url')}" if m.repo.get("html_url") else ""]
    return _event(
        m, f"{m.repo_uid()}:{action}:{m.repo.get('updated_at') or m.rec.get('delivery', '')}",
        m.repo.get("updated_at") if action != "deleted" else None, f"repo.{action}",
        f"{m.full}: {verb} by {by}", "\n".join(f for f in facts if f), [m.repo_ref()],
        _people(m.user("by", m.sender)),
    )


MAPPERS = {
    "push": _push,
    "pull_request": _pull_request,
    "pull_request_review": _review,
    "pull_request_review_comment": _comment,
    "issue_comment": _comment,
    "issues": _issue,
    "dependabot_alert": _dependabot_alert,
    "workflow_run": _workflow_run,
    "release": _release,
    "repository": _repository,
}


def to_event(record: dict, instance: str, jira_site: str, domains: tuple[str, ...],
             commenting_app: str = "",
             green_workflows: frozenset[str] = frozenset()) -> dict | None:
    """One delivery as an event, or None when it is no news."""
    mapper = MAPPERS.get(record.get("event") or "")
    payload = record.get("payload")
    if not mapper or not isinstance(payload, dict) or not (payload.get("repository") or {}).get(
            "node_id"):
        return None
    return mapper(_Map(record, instance, jira_site, domains, commenting_app, green_workflows))
