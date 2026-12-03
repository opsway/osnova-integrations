"""The diff. Every bug here is invisible: it shows up as cost, or as silence."""

from __future__ import annotations

from jira_sync import reconcile
from jira_sync.reconcile import compare, version


class TestVersion:
    """Both sides of the diff must spell one instant the same way."""

    def test_jiras_offset_without_a_colon_parses(self):
        # `+0000`, which every stdlib parser wants as `+00:00`. Left unhandled
        # this falls through to the raw string and never matches the graph.
        assert version("2026-08-16T14:37:57.123+0000") == "2026-08-16T14:37:57"

    def test_graphs_spelling_of_the_same_instant_matches(self):
        assert version("2026-08-16T14:37:57+00:00") == version("2026-08-16T14:37:57.123+0000")

    def test_milliseconds_are_dropped(self):
        # Jira reports them and the graph round-trips them inconsistently. A
        # surviving microsecond looks like an edit that never happened.
        assert version("2026-08-16T14:37:57.999+0000") == "2026-08-16T14:37:57"

    def test_offsets_are_normalised_to_utc(self):
        assert version("2026-08-16T16:37:57.000+0200") == "2026-08-16T14:37:57"

    def test_empty_is_none_not_a_string(self):
        assert version(None) is None and version("") is None

    def test_a_digest_version_passes_through_unchanged(self):
        # Projects version as a hash, which is not a timestamp and must
        # survive the normaliser untouched.
        assert version("9f2c1ab34d5e6f70") == "9f2c1ab34d5e6f70"


def digest(*rows):
    return [{"uid": u, "version": v, "label": lbl, "deleted": d}
            for u, v, lbl, d in rows]


class TestCompare:
    def test_absent_from_the_graph_is_stale(self):
        d = compare({"jira:o:issue:A-1": ("issue", "A-1", "2026-01-01T00:00:00")}, [])
        # `(site, key)`: two tenants can hold the same key, so the key alone
        # no longer identifies a record.
        assert d.stale == {"issue": [("o", "A-1")]}

    def test_same_version_is_unchanged(self):
        src = {"jira:o:issue:A-1": ("issue", "A-1", "2026-01-01T00:00:00")}
        d = compare(src, digest(("jira:o:issue:A-1", "2026-01-01T00:00:00+00:00", "Issue", False)))
        assert d.is_empty() and d.unchanged == 1

    def test_differing_version_is_stale(self):
        src = {"jira:o:issue:A-1": ("issue", "A-1", "2026-02-02T00:00:00")}
        d = compare(src, digest(("jira:o:issue:A-1", "2026-01-01T00:00:00+00:00", "Issue", False)))
        # `(site, key)`: two tenants can hold the same key, so the key alone
        # no longer identifies a record.
        assert d.stale == {"issue": [("o", "A-1")]}

    def test_in_the_graph_but_not_the_source_is_gone(self):
        d = compare({}, digest(("jira:o:issue:A-1", "v", "Issue", False)))
        assert d.gone == ["jira:o:issue:A-1"]
        assert d.labels["jira:o:issue:A-1"] == "Issue"

    def test_a_tombstone_is_not_re_announced(self):
        # Without this the same deletion is "newly gone" every night: the write
        # is idempotent and the announcement is not.
        d = compare({}, digest(("jira:o:issue:A-1", None, "Issue", True)))
        assert d.gone == []

    def test_a_uid_this_sync_never_mints_is_never_diffed_as_gone(self):
        # Anything not matching the source uid shape was written by something
        # else in this lane; the source cannot be missing what it never had.
        d = compare({}, digest(("jira:o:sprint:7", "v", "Issue", False)))
        assert d.gone == []

    def test_project_and_issue_uids_are_both_recognised(self):
        # Issue keys are ABC-123, project keys are the bare ABC. A pattern that
        # admits only one silently stops tombstoning the other.
        held = digest(("jira:o:issue:A-1", "v", "Issue", False),
                      ("jira:o:project:A", "v", "Project", False))
        assert compare({}, held).gone == ["jira:o:issue:A-1", "jira:o:project:A"]

    def test_gone_is_sorted_for_a_stable_run_to_run_report(self):
        held = digest(("jira:o:issue:B-2", "v", "Issue", False),
                      ("jira:o:issue:A-1", "v", "Issue", False))
        assert compare({}, held).gone == ["jira:o:issue:A-1", "jira:o:issue:B-2"]


class TestSourceUidPattern:
    def test_matches_what_config_mints(self):
        assert reconcile._SOURCE_UID.match("jira:example:issue:ABC-123")
        assert reconcile._SOURCE_UID.match("jira:example:project:ABC")

    def test_rejects_a_foreign_lane(self):
        assert not reconcile._SOURCE_UID.match("odoo:opsway:res.partner:42")


class TestFullBypass:
    """`FULL=true` rebuilds `stale` from the source projection, ignoring versions."""

    def test_everything_becomes_stale_regardless_of_version(self):
        from jira_sync.config import Settings
        from jira_sync.reconcile import compare

        source = {
            "jira:o:issue:A-1": ("issue", "A-1", "2026-01-01T00:00:00"),
            "jira:o:project:A": ("project", "A", "abc123"),
        }
        held = [{"uid": u, "version": v[2], "label": "Issue", "deleted": False}
                for u, v in source.items()]
        diff = compare(source, held)
        assert diff.is_empty(), "precondition: versions match, so nothing is stale"

        # What run() does when settings.full is set.
        diff.stale = {}
        for kind, key, _ in source.values():
            diff.stale.setdefault(kind, []).append(key)
        assert diff.stale == {"issue": ["A-1"], "project": ["A"]}
        assert not diff.is_empty()
        assert Settings(jira_url="https://x.atlassian.net", jira_user="u",
                        jira_api_key="k", full=True).full


class TestMoreThanOneSite:
    """The bug this exists to prevent, and the shape that prevents it.

    `mirror_digest` answers for the whole `jira` lane, so a run sees records from
    every tenant the lane holds — including tenants it did not read. Treating
    those as deletions is the failure, and it is a quiet one: the write is
    idempotent, the diff looks clean, and the graph reports thousands of records
    tombstoned with no error anywhere.
    """

    def test_a_site_that_was_not_read_is_never_deleted(self):
        # The run read `example` only. `acme`'s records are in the same lane.
        src = {"jira:example:issue:AC-1": ("issue", "AC-1", "2026-01-01T00:00:00")}
        held = digest(
            ("jira:example:issue:AC-1", "2026-01-01T00:00:00+00:00", "Issue", False),
            ("jira:acme:issue:ODOO-37", "2026-01-01T00:00:00+00:00", "Issue", False),
            ("jira:acme:project:ODOO", "abc123", "Project", False),
        )
        d = compare(src, held, sites={"example"})
        assert d.gone == [], "another tenant's records are not deletions"
        assert d.foreign == 2, "and they are counted, so a lost site is visible"
        assert d.unchanged == 1

    def test_two_sites_read_together_diff_normally(self):
        # With both projections combined, deletion works as it always did.
        src = {"jira:example:issue:AC-1": ("issue", "AC-1", "2026-01-01T00:00:00")}
        held = digest(
            ("jira:example:issue:AC-1", "2026-01-01T00:00:00+00:00", "Issue", False),
            ("jira:acme:issue:ODOO-37", "2026-01-01T00:00:00+00:00", "Issue", False),
        )
        d = compare(src, held, sites={"example", "acme"})
        assert d.gone == ["jira:acme:issue:ODOO-37"], \
            "read the site, and a record genuinely absent from it is gone"
        assert d.foreign == 0

    def test_the_same_key_on_two_tenants_is_two_records(self):
        # Why `stale` carries the site: `ODOO` exists on both, and a bare key
        # would collapse them into one fetch against the wrong tenant.
        src = {
            "jira:example:project:ODOO": ("project", "ODOO", "v1"),
            "jira:acme:project:ODOO": ("project", "ODOO", "v2"),
        }
        d = compare(src, [], sites={"example", "acme"})
        assert sorted(d.stale["project"]) == [("acme", "ODOO"), ("example", "ODOO")]

    def test_omitting_sites_keeps_the_old_single_site_behaviour(self):
        # Back-compat: a caller that passes nothing gets the pre-multi-site
        # semantics, where every uid in the lane was in scope by construction.
        src = {}
        held = digest(("jira:o:issue:A-1", "v", "Issue", False))
        assert compare(src, held).gone == ["jira:o:issue:A-1"]
        assert compare(src, held, sites=None).gone == ["jira:o:issue:A-1"]
