from github_reader import ci, record
from github_reader.github import RUNS_WINDOW
from github_reader.people import Directory


def test_directory_prefers_fixed_and_home_domain():
    d = Directory(["example.com"], {"Bob": "bob@example.com"})
    d.load([
        {"login": "Anna", "name": "Anna K",
         "organizationVerifiedDomainEmails": ["zz@example.com", "anna@example.com"]},
        {"login": "bob", "name": "Bob", "organizationVerifiedDomainEmails": ["b@other.org"]},
        {"login": "nomail", "name": None, "organizationVerifiedDomainEmails": []},
    ])
    assert d.lookup(["anna", "BOB", "nomail", "stranger", ""]) == {
        "anna": {"email": "anna@example.com", "name": "Anna K"},
        "bob": {"email": "bob@example.com", "name": "Bob"},
    }
    assert d.at_home("X@Example.com") and not d.at_home("x@example.com.evil.io")


def test_logins_found_anywhere():
    payload = {
        "sender": {"login": "a", "type": "User"},
        "pull_request": {"user": {"login": "b", "type": "User"},
                         "requested_reviewers": [{"login": "c", "type": "User"}]},
        "commits": [{"author": {"name": "D", "email": "d@x", "username": "d"}}],
        "repository": {"name": "login-is-not-a-user", "login": "no-type-key"},
    }
    assert record.logins_in(payload) == {"a", "b", "c", "d"}


def test_accounts():
    assert record.accounts_of({"organization": {"login": "OpsWay"},
                               "repository": {"owner": {"login": "opsway"}},
                               "installation": {"account": {"login": "other"}}}) == {
        "opsway", "other"}
    assert record.accounts_of({"sender": {"login": "x"}}) == set()


def test_ci_context():
    run = {"run_number": 5}
    assert ci.context(run, [{"id": 4, "run_number": 4, "conclusion": "failure"},
                            {"id": 3, "run_number": 3, "conclusion": "success"},
                            {"id": 6, "run_number": 6, "conclusion": "success"}]) == {
        "previous_conclusion": "failure", "last_success_id": 3, "window_exhausted": False}
    assert ci.context(run, []) == {
        "previous_conclusion": None, "last_success_id": None, "window_exhausted": False}
    red = [{"id": i, "run_number": i, "conclusion": "failure"} for i in range(1, RUNS_WINDOW + 1)]
    assert ci.context({"run_number": 99}, red)["window_exhausted"] is True


def test_ci_context_looks_through_runs_without_a_verdict():
    # failure, then a run cancelled by a newer push, then this one: still a recovery.
    earlier = [{"id": 3, "run_number": 3, "conclusion": "failure"},
               {"id": 4, "run_number": 4, "conclusion": "cancelled"},
               {"id": 2, "run_number": 2, "conclusion": "success"}]
    assert ci.context({"run_number": 5}, earlier) == {
        "previous_conclusion": "failure", "last_success_id": 2, "window_exhausted": False}


def test_ci_context_a_rerun_follows_its_previous_attempt():
    earlier = [{"id": 4, "run_number": 4, "conclusion": "success"}]
    rerun = {"run_number": 5, "run_attempt": 2}
    assert ci.context(rerun, earlier, "failure")["previous_conclusion"] == "failure"
    assert ci.context(rerun, earlier, "cancelled")["previous_conclusion"] == "success"
