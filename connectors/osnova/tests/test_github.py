"""readers/github's deliveries as OSNOVA events."""

from __future__ import annotations

import json
import re

import httpx
import respx

from osnova_connector import github as gh
from osnova_connector.app import handle
from test_connector import OBSERVE, S, push

UID = re.compile(r"^[a-z][a-z0-9-]*(?::[^:\s]+){2,}$")
REPO = {
    "node_id": "R_kgDOabc",
    "full_name": "opsway/osnova",
    "html_url": "https://github.com/opsway/osnova",
    "default_branch": "main",
    "fork": False,
    "private": True,
    "pushed_at": 1793793600,
    "owner": {"login": "opsway", "type": "Organization"},
}
ANNA = {"login": "Anna-K", "type": "User"}
BOT = {"login": "dependabot[bot]", "type": "Bot"}
PEOPLE = {"anna-k": {"email": "anna@example.com", "name": "Anna K"}}


def rec(event: str, payload: dict, people=None, ci=None) -> dict:
    return {"delivery": "d-1", "event": event, "received_at": "2026-11-04T12:00:00+00:00",
            "host": "github.com", "people": PEOPLE if people is None else people, "ci": ci,
            "payload": {"repository": REPO, "sender": ANNA, **payload}}


def ev(record: dict, commenting_app="", green=()) -> dict | None:
    return gh.to_event(record, "opsway", "example", ("example.com",), commenting_app,
                       frozenset(green))


def commit(sha="a1b2c3d4e5", message="OSNOVA-7 read the webhook\n\nbody", username="Anna-K",
           email="anna@example.com", name="Anna K", distinct=True) -> dict:
    return {"id": sha, "message": message, "distinct": distinct,
            "url": f"https://github.com/opsway/osnova/commit/{sha}",
            "author": {"name": name, "email": email, "username": username}}


def a_push(*commits, ref="refs/heads/main", **over) -> dict:
    return rec("push", {"ref": ref, "after": "f" * 40, "deleted": False,
                        "compare": "https://github.com/opsway/osnova/compare/x...y",
                        "pusher": {"name": "anna-k", "email": "anna@example.com"},
                        "commits": list(commits), **over})


def every_uid_is_one(e: dict) -> None:
    for r in e["refs"]:
        assert UID.match(r["uid"]), r
    for p in e["people"]:
        assert UID.match(p["uid"]), p


class TestPush:
    def test_one_event_per_push(self):
        e = ev(a_push(commit(), commit("b2", "fix typo", distinct=True)))
        every_uid_is_one(e)
        assert e["id"] == f"github:github.com:repo:R_kgDOabc:push:main:{'f' * 40}"
        assert e["source"] == "github" and e["type"] == "push"
        assert e["title"] == "opsway/osnova: 2 commits to main by Anna K"
        assert e["t"].startswith("2026-11-0")  # repository.pushed_at, epoch seconds
        assert "- OSNOVA-7 read the webhook (a1b2c3d, Anna K)" in e["summary"]
        uids = [r["uid"] for r in e["refs"]]
        assert uids[0] == "github:github.com:repo:R_kgDOabc"
        assert "github:github.com:commit:a1b2c3d4e5" in uids
        assert "jira:example:issue:OSNOVA-7" in uids
        assert e["people"] == [{"name": "Anna K", "email": "anna@example.com", "part": "author",
                                "uid": "email:opsway:anna@example.com"}]

    def test_single_commit_names_its_subject(self):
        assert ev(a_push(commit()))["title"].endswith(": OSNOVA-7 read the webhook")

    def test_no_news(self):
        assert ev(a_push(commit(distinct=False))) is None  # already pushed elsewhere
        assert ev(a_push(commit(), ref="refs/tags/v1")) is None
        assert ev(a_push(commit(), deleted=True)) is None

    def test_a_bot_pushing_its_own_commits_is_no_news(self):
        dependabot = commit(username="dependabot[bot]", name="dependabot[bot]")
        assert ev(a_push(dependabot, sender=BOT)) is None
        by_address = commit(username=None, name="x",
                            email="49699333+dependabot[bot]@users.noreply.github.com")
        assert ev(a_push(by_address, sender=BOT)) is None

    def test_a_colleague_pushing_an_agents_commits_is_news(self):
        autofix = commit(username=None, name="Copilot Autofix powered by AI",
                         email="175728472+Copilot@users.noreply.github.com")
        assert gh.is_bot(None, email=autofix["author"]["email"])
        e = ev(a_push(autofix))
        assert e["title"].startswith("opsway/osnova: 1 commit to main by Copilot Autofix")
        # The agent is no person; the colleague who pushed it is.
        assert e["people"] == [{"name": "Anna K", "email": "anna@example.com", "part": "by",
                                "uid": "email:opsway:anna@example.com"}]

    def test_a_fork_pulling_upstream_is_dropped(self):
        fork = {**REPO, "fork": True}
        upstream = [commit(f"s{i}", "upstream change", username="odoo-dev",
                           email="dev@odoo.com", name="Odoo Dev")
                    for i in range(gh.FORK_SYNC_MIN + 1)]
        p = a_push(*upstream)
        p["payload"]["repository"] = fork
        assert ev(p) is None
        p = a_push(*upstream, commit())
        p["payload"]["repository"] = fork
        assert ev(p)["title"].startswith(f"opsway/osnova: {gh.FORK_SYNC_MIN + 2} commits")

    def test_a_forks_own_work_is_news_whoever_wrote_it(self):
        # A client's fork (opsway/acme): a subcontractor nobody can name, a few commits.
        p = a_push(commit(username="sub", email="dev@subcontractor.example", name="Sub"))
        p["payload"]["repository"] = {**REPO, "fork": True}
        assert ev(p)["title"] == "opsway/osnova: 1 commit to main by Sub: OSNOVA-7 read the webhook"

    def test_a_long_push_is_cut(self):
        many = [commit(f"c{i}", f"change {i}", username=f"dev{i}", name=f"Dev {i}",
                       email=f"d{i}@x.com") for i in range(gh.COMMITS_SHOWN + 5)]
        e = ev(a_push(*many))
        assert e["title"].endswith("by Dev 0, Dev 1, Dev 2 and 32 more")
        assert e["summary"].count("\n- ") == gh.COMMITS_SHOWN  # 30 listed, then "… and 5 more"
        assert "- … and 5 more" in e["summary"]
        assert len([r for r in e["refs"] if ":commit:" in r["uid"]]) == gh.COMMITS_SHOWN

    def test_a_key_cited_twice_is_one_ref(self):
        e = ev(a_push(commit(message="OSNOVA-7 one"), commit("b2", "OSNOVA-7 two"),
                      ref="refs/heads/OSNOVA-7-reader"))
        assert [r["uid"] for r in e["refs"]].count("jira:example:issue:OSNOVA-7") == 1

    def test_an_author_nobody_knows_is_their_account(self):
        e = ev(a_push(commit(username="ext", email="ext@client.com", name="Ext")))
        assert {"name": "Ext", "part": "author", "uid": "github:github.com:account:ext"} in e[
            "people"]

    def test_an_opsway_address_needs_no_directory(self):
        e = ev(a_push(commit(username=None, email="Peter@Example.com", name="Peter")))
        assert e["people"][0]["uid"] == "email:opsway:peter@example.com"

    def test_jira_keys_are_keys(self):
        assert gh.jira_keys("LMN2-118 utf-8 UTF-8 SHA-256 osnova-7 OSNOVA-7 LMN2-118 "
                            "RC-01") == ["LMN2-118", "OSNOVA-7"]


def pr(**over) -> dict:
    return {"number": 12, "node_id": "PR_x", "title": "Read GitHub (OSNOVA-7)",
            "html_url": "https://github.com/opsway/osnova/pull/12", "user": ANNA, "draft": False,
            "body": "Adds readers/github.", "updated_at": "2026-11-04T11:00:00Z",
            "merged": False, "merged_at": None, "additions": 10, "deletions": 2,
            "changed_files": 3, "head": {"ref": "osnova-7-reader"}, "base": {"ref": "main"},
            **over}


class TestPullRequest:
    def test_opened(self):
        e = ev(rec("pull_request", {"action": "opened", "pull_request": pr()}))
        every_uid_is_one(e)
        assert e["type"] == "pr.opened"
        assert e["title"] == "opsway/osnova#12 Read GitHub (OSNOVA-7): opened by Anna K"
        assert e["refs"][0] == {"uid": "github:github.com:pull:R_kgDOabc#12",
                                "label": "opsway/osnova#12 Read GitHub (OSNOVA-7)",
                                "url": "https://github.com/opsway/osnova/pull/12"}
        assert {"uid": "jira:example:issue:OSNOVA-7"} in e["refs"]
        assert "Branch: osnova-7-reader → main" in e["summary"]
        assert e["summary"].endswith("Adds readers/github.")

    def test_merged_is_its_own_kind(self):
        e = ev(rec("pull_request", {"action": "closed", "sender": {"login": "lead", "type": "User"},
                                    "pull_request": pr(merged=True,
                                                       merged_at="2026-11-04T11:30:00Z")}))
        assert e["type"] == "pr.merged" and e["t"] == "2026-11-04T11:30:00Z"
        assert e["title"].endswith("merged into main by lead")
        assert [p["part"] for p in e["people"]] == ["author", "by"]

    def test_review_requested_names_the_reviewer(self):
        e = ev(rec("pull_request", {"action": "review_requested", "pull_request": pr(),
                                    "requested_reviewer": {"login": "lead", "type": "User"}}))
        assert e["title"].endswith("review requested from lead by Anna K")
        assert {"name": "lead", "part": "reviewer",
                "uid": "github:github.com:account:lead"} in e["people"]
        assert ":review_requested:lead:" in e["id"]

    def test_no_news(self):
        assert ev(rec("pull_request", {"action": "synchronize", "pull_request": pr()})) is None
        assert ev(rec("pull_request", {"action": "labeled", "pull_request": pr()})) is None

    def test_a_bot_sending_it_is_no_news(self):
        assert ev(rec("pull_request", {"action": "assigned", "sender": BOT,
                                       "pull_request": pr(), "assignee": ANNA})) is None

    def test_a_bots_pull_request_is_no_news_even_merged_by_a_colleague(self):
        merged = pr(user=BOT, merged=True, merged_at="2026-11-04T11:30:00Z")
        assert ev(rec("pull_request", {"action": "closed", "pull_request": merged})) is None

    def test_a_team_review_request_id_has_no_spaces(self):
        e = ev(rec("pull_request", {"action": "review_requested", "pull_request": pr(),
                                    "requested_team": {"name": "Core Team", "slug": "core-team"}}))
        assert e["title"].endswith("review requested from Core Team by Anna K")
        assert ":review_requested:core-team:" in e["id"] and " " not in e["id"]
        assert ":opened:-:" in ev(rec("pull_request", {"action": "opened",
                                                       "pull_request": pr()}))["id"]


# The push in REPO is at 2026-11-04T12:00:00Z (repository.pushed_at).
PULL_SEEN = {"number": 12, "state": "open", "draft": False, "title": "Read GitHub (OSNOVA-7)",
             "html_url": "https://github.com/opsway/osnova/pull/12", "merged_at": None,
             "user": {"login": "Anna-K", "type": "User"}}


def branch_push(pulls, **over) -> dict:
    r = a_push(commit(), ref="refs/heads/osnova-7-reader", **over)
    r["pulls"] = pulls
    return r


class TestPushAndItsPullRequest:
    """OSNOVA-90: a new branch's push and its pull request are one event; later commits to an
    open pull request are its episode."""

    def test_new_branch_whose_pull_request_opened_in_the_hold_is_left_to_it(self):
        held = branch_push([{**PULL_SEEN, "created_at": "2026-11-04T12:00:03Z"}],
                           created=True)
        held["held_seconds"] = 120
        assert ev(held) is None

    def test_the_pull_request_lists_the_push_commits(self):
        e = ev({**rec("pull_request", {"action": "opened", "pull_request": pr(commits=2)}),
                "commits": [commit(), commit("b2c3d4", "LMN2-118 second", name="Ext")]})
        assert "Commits (2):\n- OSNOVA-7 read the webhook (a1b2c3d, Anna K)\n" \
               "- LMN2-118 second (b2c3d4, Ext)" in e["summary"]
        assert e["summary"].endswith("Adds readers/github.")
        uids = [r["uid"] for r in e["refs"]]
        assert "github:github.com:commit:a1b2c3d4e5" in uids
        assert "jira:example:issue:LMN2-118" in uids
        assert "episode" not in e  # pull request events are as they were

    def test_new_branch_without_a_pull_request_goes_after_the_hold(self):
        held = branch_push([], created=True)
        held["held_seconds"] = 120
        e = ev(held)
        assert e["type"] == "push" and "episode" not in e
        assert e["id"] == f"github:github.com:repo:R_kgDOabc:push:osnova-7-reader:{'f' * 40}"
        assert e["t"].startswith("2026-11-04T12:00:00")  # when it was pushed, not released

    def test_a_closed_pull_request_from_before_does_not_carry_it(self):
        old = {**PULL_SEEN, "state": "closed", "created_at": "2026-10-01T09:00:00Z"}
        e = ev(branch_push([old], created=True))
        assert e["type"] == "push" and "episode" not in e

    def test_a_bots_pull_request_does_not_carry_it(self):
        bots = {**PULL_SEEN, "created_at": "2026-11-04T12:00:03Z",
                "user": {"login": "dependabot[bot]", "type": "Bot"}}
        assert ev(branch_push([bots], created=True))["type"] == "push"

    def test_push_to_a_branch_with_an_open_pull_request_is_its_episode(self):
        e = ev(branch_push([{**PULL_SEEN, "created_at": "2026-11-03T08:00:00Z"}]))
        every_uid_is_one(e)
        # The pull request's own uid, as its pr.* events ref it.
        assert e["episode"] == "github:github.com:pull:R_kgDOabc#12"
        assert {"uid": "github:github.com:pull:R_kgDOabc#12",
                "label": "opsway/osnova#12 Read GitHub (OSNOVA-7)",
                "url": "https://github.com/opsway/osnova/pull/12"} in e["refs"]
        assert "Pull request: #12 Read GitHub (OSNOVA-7)" in e["summary"]
        assert e["episode"] == ev(rec("pull_request", {"action": "opened",
                                                       "pull_request": pr()}))["refs"][0]["uid"]

    def test_every_later_commit_is_the_same_episode(self):
        before = {**PULL_SEEN, "created_at": "2026-11-03T08:00:00Z"}
        one = ev(branch_push([before]))
        two = ev(branch_push([before], after="e" * 40))
        assert one["id"] != two["id"] and one["episode"] == two["episode"]

    def test_main_pushes_are_untouched(self):
        # No `pulls` (the reader looks nothing up for main): the event as before this change.
        e = ev(a_push(commit()))
        assert set(e) == {"id", "t", "source", "type", "title", "summary", "refs", "people"}
        assert e["summary"] == ("- OSNOVA-7 read the webhook (a1b2c3d, Anna K)\n\n"
                                "Compare: https://github.com/opsway/osnova/compare/x...y")
        assert e == ev({**a_push(commit()), "pulls": None})

    def test_pushed_at_is_the_line(self):
        assert REPO["pushed_at"] == 1793793600  # 2026-11-04T12:00:00Z, which these tests use
        same_second = {**PULL_SEEN, "created_at": "2026-11-04T12:00:00Z"}
        assert ev(branch_push([same_second], created=True)) is None
        merged_since = {**PULL_SEEN, "state": "closed", "merged_at": "2026-11-04T12:01:30Z",
                        "created_at": "2026-11-04T12:00:30Z"}
        assert ev(branch_push([merged_since], created=True)) is None  # its pr.opened went
        a_second_before = {**PULL_SEEN, "created_at": "2026-11-04T11:59:59Z"}
        assert ev(branch_push([a_second_before]))["episode"].endswith("#12")

    def test_the_oldest_open_pull_request_is_the_episode(self):
        e = ev(branch_push([{**PULL_SEEN, "number": 15, "created_at": "2026-11-03T09:00:00Z"},
                            {**PULL_SEEN, "created_at": "2026-11-03T08:00:00Z"}]))
        assert e["episode"] == "github:github.com:pull:R_kgDOabc#12"

    def test_failed_lookup_goes_as_before(self):
        e = ev(branch_push(None, created=True))
        assert e["type"] == "push" and "episode" not in e

    @respx.mock
    async def test_handle_sends_nothing_for_a_push_its_pull_request_carries(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(200, json={"accepted": []}))
        held = branch_push([{**PULL_SEEN, "created_at": "2026-11-04T12:01:00Z"}], created=True)
        assert await handle("github", push(held), S) == (204, "no event")
        assert not route.called

    @respx.mock
    async def test_handle_sends_the_episode(self):
        e = ev(branch_push([{**PULL_SEEN, "created_at": "2026-11-03T08:00:00Z"}]))
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(200, json={"accepted": [e["id"]]}))
        rec_ = branch_push([{**PULL_SEEN, "created_at": "2026-11-03T08:00:00Z"}])
        assert await handle("github", push(rec_), S) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["episode"] == "github:github.com:pull:R_kgDOabc#12"


class TestReviewAndComments:
    def test_review(self):
        e = ev(rec("pull_request_review", {
            "action": "submitted", "pull_request": pr(),
            "review": {"node_id": "PRR_1", "state": "approved", "body": "",
                       "user": {"login": "lead", "type": "User"},
                       "submitted_at": "2026-11-04T11:10:00Z"}}))
        assert e["id"] == "github:github.com:review:PRR_1:approved"
        assert e["type"] == "pr.review" and e["title"].endswith(": approved by lead")
        assert e["refs"][0]["uid"] == "github:github.com:pull:R_kgDOabc#12"

    def test_bare_commented_review_is_no_news(self):
        assert ev(rec("pull_request_review", {
            "action": "submitted", "pull_request": pr(),
            "review": {"node_id": "PRR_2", "state": "commented", "body": "",
                       "user": ANNA}})) is None

    def test_comment_on_a_pull_request_meets_it(self):
        e = ev(rec("issue_comment", {
            "action": "created",
            "issue": {"number": 12, "title": "Read GitHub", "user": ANNA,
                      "pull_request": {"url": "…"}},
            "comment": {"node_id": "IC_1", "body": "Looks good, see LMN-5",
                        "user": {"login": "lead", "type": "User"},
                        "updated_at": "2026-11-04T11:20:00Z",
                        "html_url": "https://github.com/opsway/osnova/pull/12#c1"}}))
        every_uid_is_one(e)
        assert e["id"] == "github:github.com:comment:IC_1:2026-11-04T11:20:00Z"
        assert e["type"] == "comment" and e["summary"] == "Looks good, see LMN-5"
        uids = [r["uid"] for r in e["refs"]]
        assert "github:github.com:pull:R_kgDOabc#12" in uids
        assert "jira:example:issue:LMN-5" in uids

    def test_review_comment_says_where(self):
        e = ev(rec("pull_request_review_comment", {
            "action": "edited", "pull_request": pr(),
            "comment": {"node_id": "RC_1", "body": "Rename this", "path": "src/app.py",
                        "user": ANNA, "updated_at": "2026-11-04T11:21:00Z"}}))
        assert e["type"] == "comment.edited"
        assert e["summary"] == "On src/app.py:\nRename this"
        assert e["title"] == "opsway/osnova#12: review comment edited by Anna K"

    def test_bot_comment_is_no_news(self):
        # Written by a bot, whoever the sender: a coverage report.
        assert ev(rec("issue_comment", {
            "action": "created", "issue": {"number": 3, "user": ANNA},
            "comment": {"node_id": "IC_2", "body": "Coverage 80%", "user": BOT}})) is None
        # Sent by a bot: an edit a bot made to a colleague's comment.
        assert ev(rec("issue_comment", {
            "action": "edited", "sender": BOT, "issue": {"number": 3, "user": ANNA},
            "comment": {"node_id": "IC_3", "body": "Fixed link", "user": ANNA}})) is None

    def live(self, action="created", user=None, **over) -> dict:
        app = {"login": "example-deployment[bot]", "type": "Bot"}
        return rec("issue_comment", {
            "action": action, "sender": app,
            "issue": {"number": 12, "title": "Read GitHub", "user": ANNA,
                      "pull_request": {"url": "…"}},
            "comment": {"node_id": "IC_4", "user": user or app,
                        "updated_at": "2026-12-30T11:20:00Z",
                        "body": "Live since 30 Dec 2026, 12:20 Warsaw time: opsway. "
                                "Not yet: 4 others. LMN-5"}, **over})

    def test_the_named_apps_comment_is_news_of_the_pull_request_and_its_ticket(self):
        e = ev(self.live(), "example-deployment")
        every_uid_is_one(e)
        assert e["type"] == "comment" and e["summary"].startswith("Live since 30 Dec 2026")
        uids = [r["uid"] for r in e["refs"]]
        assert "github:github.com:pull:R_kgDOabc#12" in uids
        assert "jira:example:issue:LMN-5" in uids
        assert ev(self.live("edited"), "example-deployment")["type"] == "comment.edited"

    def test_every_other_bot_stays_out_beside_the_named_app(self):
        assert ev(self.live(), "") is None
        assert ev(self.live(), "example") is None
        assert ev(self.live(user=BOT), "example-deployment") is None
        assert ev(self.live(sender=BOT), "example-deployment") is None

    @respx.mock
    async def test_the_setting_names_it(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(200, json={}))
        await handle("github", push(self.live()), S)
        assert not route.called
        named = S.model_copy(update={"commenting_app": "example-deployment"})
        assert (await handle("github", push(self.live()), named))[0] == 204
        assert route.called


class TestIssues:
    def test_opened_and_closed(self):
        issue = {"number": 3, "title": "Webhook drops", "user": ANNA, "body": "Seen twice.",
                 "html_url": "https://github.com/opsway/osnova/issues/3",
                 "updated_at": "2026-11-04T10:00:00Z", "state_reason": "completed"}
        e = ev(rec("issues", {"action": "opened", "issue": issue}))
        assert e["type"] == "issue.opened"
        assert e["refs"][0]["uid"] == "github:github.com:issue:R_kgDOabc#3"
        assert e["summary"].endswith("Seen twice.")
        e = ev(rec("issues", {"action": "closed", "issue": issue}))
        assert e["title"] == "opsway/osnova#3 Webhook drops: closed by Anna K (completed)"
        assert ev(rec("issues", {"action": "labeled", "issue": issue})) is None
        assert ev(rec("issues", {"action": "opened", "issue": issue, "sender": BOT})) is None

    def test_opened_with_the_security_label_is_a_security_alert(self):
        issue = {"number": 4, "title": "Zitadel 4.19.5", "user": BOT, "body": "Move to 4.23.2.",
                 "labels": [{"name": "security"}], "updated_at": "2026-11-04T10:00:00Z"}
        e = ev(rec("issues", {"action": "opened", "issue": issue, "sender": BOT}))
        every_uid_is_one(e)
        assert e["type"] == "security-alert"
        assert e["refs"][0]["uid"] == "github:github.com:issue:R_kgDOabc#4"
        e = ev(rec("issues", {"action": "closed", "issue": issue, "sender": BOT}))
        assert e["type"] == "issue.closed"
        assert e["refs"][0]["uid"] == "github:github.com:issue:R_kgDOabc#4"


class TestDependabotAlert:
    def alert(self, action="created", ghsa="GHSA-1", severity="high", scope="development",
              when="2026-11-04T10:00:00Z", **over):
        return ev(rec("dependabot_alert", {"action": action, "sender": BOT, "alert": {
            "number": 7, "updated_at": when, "dismissed_by": None, "dismissed_reason": None,
            "dependency": {"package": {"ecosystem": "npm", "name": "@scope/tar"},
                           "manifest_path": "core/package-lock.json", "scope": scope},
            "security_advisory": {"ghsa_id": ghsa, "summary": "Writes outside its folder"},
            "security_vulnerability": {"severity": severity,
                                       "first_patched_version": {"identifier": "8.0.2"}},
            **over}}))

    def test_created(self):
        e = self.alert()
        every_uid_is_one(e)
        assert e["type"] == "security-alert"
        assert e["refs"][0]["uid"] == "github:github.com:package:R_kgDOabc#npm/@scope/tar"
        for said in ("8.0.2", "high", "https://github.com/advisories/GHSA-1", "development",
                     "core/package-lock.json", "package%3A%40scope%2Ftar"):
            assert said in e["summary"]
        assert e["title"].startswith("opsway/osnova: ") and "@scope/tar" in e["title"]

    def test_a_day_s_alerts_on_one_package_are_one_event_until_one_is_worse(self):
        first = self.alert()["id"]
        assert self.alert(ghsa="GHSA-2", when="2026-11-04T10:00:09Z")["id"] == first
        others = [self.alert(severity="critical"), self.alert(scope="runtime"),
                  self.alert(when="2026-11-05T10:00:00Z"), self.alert(action="reintroduced")]
        assert len({first, *(e["id"] for e in others)}) == 5

    def test_a_fix_is_an_ordinary_event_on_the_same_record(self):
        fixed = self.alert(action="fixed")
        assert fixed["type"] == "security-alert.fixed"
        assert fixed["refs"][0] == self.alert()["refs"][0]
        dismissed = self.alert(action="dismissed", dismissed_by=ANNA,
                               dismissed_reason="tolerable_risk")
        assert dismissed["type"] == "security-alert.dismissed"
        assert dismissed["people"][0]["uid"] == "email:opsway:anna@example.com"

    def test_no_news(self):
        assert self.alert(severity="medium") is None
        assert self.alert(action="auto_dismissed") is None


def a_run(conclusion="failure", branch="main", pulls=(), ci=None, actor=ANNA, run_id=901):
    return rec("workflow_run", {"action": "completed", "workflow_run": {
        "id": run_id, "name": "tests", "workflow_id": 77, "run_attempt": 1,
        "path": ".github/workflows/tests.yml",
        "conclusion": conclusion, "head_branch": branch, "head_sha": "ABCDEF1234",
        "event": "push", "html_url": f"https://github.com/opsway/osnova/actions/runs/{run_id}",
        "updated_at": "2026-11-04T11:40:00Z", "pull_requests": list(pulls),
        "triggering_actor": actor, "actor": actor,
        "head_commit": {"message": "OSNOVA-7 wire it", "author": {"name": "Anna K",
                                                                  "email": "anna@example.com"}}},
    }, ci=ci)


class TestCi:
    def test_a_failure_is_an_episode_of_its_red_stretch(self):
        ci = {"previous_conclusion": "failure", "last_success_id": 880, "window_exhausted": False}
        e = ev(a_run(ci=ci))
        every_uid_is_one(e)
        assert e["type"] == "ci.failed"
        assert e["id"] == "github:github.com:run:901:1:failure"
        assert e["episode"] == "github:github.com:workflow:77@main:after:880"
        assert e["title"] == "opsway/osnova: tests failed on main (OSNOVA-7 wire it)"
        uids = [r["uid"] for r in e["refs"]]
        assert uids[0] == "github:github.com:workflow:77"
        assert "github:github.com:commit:abcdef1234" in uids
        # The next failure in the same stretch is a new event of the same episode.
        assert ev(a_run(ci=ci, run_id=902))["episode"] == e["episode"]

    def test_unknown_stretch(self):
        assert ev(a_run())["episode"].endswith(":after:unknown")
        long_red = {"previous_conclusion": "failure", "last_success_id": None,
                    "window_exhausted": True}
        assert ev(a_run(ci=long_red))["episode"].endswith(":after:long-ago")

    def test_recovered(self):
        e = ev(a_run("success", ci={"previous_conclusion": "timed_out", "last_success_id": 1,
                                    "window_exhausted": False}))
        assert e["type"] == "ci.recovered" and "episode" not in e
        assert e["title"].startswith("opsway/osnova: tests is green again on main")

    def test_no_news(self):
        assert ev(a_run("success", ci={"previous_conclusion": "success"})) is None
        assert ev(a_run("success")) is None
        assert ev(a_run("cancelled")) is None
        assert ev(a_run(branch="scratch")) is None  # no pull request, not the default branch
        assert ev(a_run(branch="deps", pulls=[{"number": 4}], actor=BOT)) is None

    def test_a_pull_requests_branch_counts(self):
        e = ev(a_run(branch="osnova-7-reader", pulls=[{"number": 12}]))
        assert {"uid": "github:github.com:pull:R_kgDOabc#12"} in e["refs"]

    NAMED = (f"{REPO['full_name']}/tests.yml",)

    def test_every_green_run_of_a_named_workflow(self):
        e = ev(a_run("success", ci={"previous_conclusion": "success"}), green=self.NAMED)
        every_uid_is_one(e)
        assert e["type"] == "ci.succeeded" and "episode" not in e
        assert e["id"] == "github:github.com:run:901:1:success"
        assert e["title"] == f"{REPO['full_name']}: tests succeeded on main (OSNOVA-7 wire it)"
        assert f"Run: {REPO['html_url']}/actions/runs/901" in e["summary"]
        assert e["refs"][0]["uid"] == "github:github.com:workflow:77"
        # The runs before it couldn't be read: still news.
        assert ev(a_run("success"), green=self.NAMED)["type"] == "ci.succeeded"

    def test_a_named_workflow_on_a_pull_request(self):
        e = ev(a_run("success", branch="osnova-7-reader", pulls=[{"number": 12}]),
               green=self.NAMED)
        assert ": tests succeeded on osnova-7-reader (" in e["title"]
        assert "Pull requests: #12" in e["summary"]
        assert {"uid": "github:github.com:pull:R_kgDOabc#12"} in e["refs"]

    def test_naming_a_workflow_changes_only_its_green_runs(self):
        red_before = {"previous_conclusion": "failure", "last_success_id": 1}
        assert ev(a_run("success", ci=red_before), green=self.NAMED)["type"] == "ci.recovered"
        assert ev(a_run(), green=self.NAMED)["type"] == "ci.failed"
        for conclusion in ("cancelled", "skipped"):
            assert ev(a_run(conclusion), green=self.NAMED) is None
        assert ev(a_run("success", branch="scratch"), green=self.NAMED) is None
        assert ev(a_run("success", branch="deps", pulls=[{"number": 4}], actor=BOT),
                  green=self.NAMED) is None

    def test_a_green_run_of_a_workflow_not_named_is_no_news(self):
        for other in (f"{REPO['full_name']}/deploy.yml", "example-org/other/tests.yml", "tests"):
            assert ev(a_run("success"), green=(other,)) is None

    @respx.mock
    async def test_the_setting_names_the_workflows(self):
        route = respx.post(OBSERVE).mock(return_value=httpx.Response(200, json={}))
        await handle("github", push(a_run("success")), S)
        assert not route.called
        named = S.model_copy(update={
            "green_workflows": f"example-org/other/deploy.yml, {self.NAMED[0]}"})
        assert (await handle("github", push(a_run("success")), named))[0] == 204
        assert route.called


class TestReleaseAndRepository:
    def test_release(self):
        e = ev(rec("release", {"action": "published", "release": {
            "node_id": "RE_1", "name": "", "tag_name": "v1.2", "body": "Notes",
            "html_url": "https://github.com/opsway/osnova/releases/v1.2", "author": ANNA,
            "published_at": "2026-11-04T09:00:00Z"}}))
        assert e["title"] == "opsway/osnova: released v1.2" and e["type"] == "release"

    def test_renamed(self):
        e = ev(rec("repository", {"action": "renamed",
                                  "changes": {"repository": {"name": {"from": "osnova-old"}}}}))
        assert e["type"] == "repo.renamed"
        assert e["title"] == "opsway/osnova: renamed from osnova-old by Anna K"
        assert e["refs"] == [{"uid": "github:github.com:repo:R_kgDOabc", "label": "opsway/osnova",
                              "url": "https://github.com/opsway/osnova"}]

    def test_a_bot_sending_them_is_no_news(self):
        release = {"node_id": "RE_2", "tag_name": "v2", "author": BOT}
        assert ev(rec("release", {"action": "published", "release": release,
                                  "sender": BOT})) is None
        assert ev(rec("repository", {"action": "archived", "sender": BOT})) is None

    def test_unknown_events_are_no_news(self):
        assert ev(rec("star", {"action": "created"})) is None
        assert ev(rec("repository", {"action": "edited"})) is None
        assert ev({"event": "push", "payload": {"repository": {}}}) is None


class TestHandle:
    @respx.mock
    async def test_into_mind(self):
        pushed = f"github:github.com:repo:R_kgDOabc:push:main:{'f' * 40}"
        route = respx.post(OBSERVE).mock(
            return_value=httpx.Response(200, json={"accepted": [pushed]}))
        status, outcome = await handle("github", push(a_push(commit()), gz=True), S)
        assert (status, outcome) == (204, "ingested")
        sent = json.loads(route.calls[0].request.content)["events"][0]
        assert sent["source"] == "github"

    async def test_not_news_never_reaches_mind(self):
        stale = push(a_push(commit(distinct=False)))
        assert await handle("github", stale, S) == (204, "no event")
        assert await handle("github", push({"event": "push"}), S) == (204, "not a GitHub record")
