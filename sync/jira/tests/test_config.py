"""Settings. Mostly about uids, because a uid mistake is not correctable later."""

from __future__ import annotations

import pytest

from jira_sync.config import Settings


def s(**kw) -> Settings:
    base = {"jira_url": "https://example.atlassian.net", "jira_user": "a@b.c",
            "jira_api_key": "t"}
    return Settings(**{**base, **kw})


class TestSiteDerivation:
    def test_cloud_tenant_becomes_the_slug(self):
        assert s().jira_site == "example"

    def test_data_center_host_skips_the_generic_first_label(self):
        # `jira.example.com` -> example, not "jira". A site slug of "jira" would
        # be identical for every customer's Data Center and is no identity.
        assert s(jira_url="https://jira.example.com").jira_site == "example"

    def test_explicit_site_wins(self):
        assert s(jira_site="legacy").jira_site == "legacy"

    def test_a_slug_that_needs_escaping_is_refused(self):
        with pytest.raises(ValueError, match="plain slug"):
            s(jira_site="ops/way")

    def test_url_must_carry_a_scheme(self):
        with pytest.raises(ValueError, match="scheme"):
            s(jira_url="example.atlassian.net")

    def test_trailing_slash_is_dropped(self):
        # Otherwise every request path becomes `//rest/api/3/...`, which some
        # proxies answer and Atlassian's edge does not.
        assert s(jira_url="https://example.atlassian.net/").jira_url.endswith("net")


class TestUid:
    def test_issue_and_project_shapes(self):
        assert s().uid("issue", "ABC-1") == "jira:example:issue:ABC-1"
        assert s().uid("project", "ABC") == "jira:example:project:ABC"

    def test_site_separates_two_jiras(self):
        a, b = s(jira_site="one"), s(jira_site="two")
        assert a.uid("issue", "ABC-1") != b.uid("issue", "ABC-1")


class TestCredentials:
    def test_missing_are_named_and_the_token_is_not(self):
        with pytest.raises(ValueError) as exc:
            Settings(jira_url="", jira_user="", jira_api_key="secret-token").require_credentials()
        message = str(exc.value)
        assert "JIRA_URL" in message and "JIRA_USER" in message
        assert "secret-token" not in message

    def test_complete_credentials_pass(self):
        s().require_credentials()


class TestScope:
    def test_read_order_is_dependency_order_regardless_of_input(self):
        # A project must exist before the issues pointing at it, or every
        # IN_PROJECT edge is silently skipped.
        assert s(entities="issue,project").read_order == ("project", "issue")

    def test_empty_means_everything(self):
        assert s().read_order == ("project", "issue", "comment")

    def test_comments_can_be_turned_off_without_losing_the_spine(self):
        assert s(entities="project,issue").read_order == ("project", "issue")

    def test_project_keys_are_upper_cased_and_trimmed(self):
        assert s(projects=" abc , Def ").project_keys == ["ABC", "DEF"]


class TestFullPass:
    """The lever that recovers a run which wrote nodes and died before edges.

    The reconciler compares node versions. Nothing about a node records whether
    its edges were drawn, so a half-finished run leaves a diff that looks clean
    and a graph that is missing every relationship --- and no later run would
    ever notice.
    """

    def test_off_by_default_because_a_full_pass_is_66000_records(self):
        assert s().full is False

    def test_can_be_turned_on(self):
        assert s(full=True).full is True


class TestMultipleSites:
    def test_one_url_is_one_site(self):
        c = s(jira_url="https://example.atlassian.net", jira_urls="")
        assert [(x.jira_site, x.url) for x in c.sites] == \
            [("example", "https://example.atlassian.net")]

    def test_jira_urls_adds_tenants(self):
        c = s(jira_url="https://example.atlassian.net",
              jira_urls="https://acme.atlassian.net")
        assert [x.jira_site for x in c.sites] == ["example", "acme"]
        assert c.site_slugs == {"example", "acme"}

    def test_a_site_mints_its_own_uids(self):
        c = s(jira_url="https://example.atlassian.net",
              jira_urls="https://acme.atlassian.net")
        example, acme = c.sites
        # The same key on two tenants is two nodes, which is the whole point of
        # the site being in the uid.
        assert example.uid("issue", "ODOO-37") == "jira:example:issue:ODOO-37"
        assert acme.uid("issue", "ODOO-37") == "jira:acme:issue:ODOO-37"

    def test_duplicates_collapse(self):
        c = s(jira_url="https://example.atlassian.net",
              jira_urls="https://example.atlassian.net/,https://acme.atlassian.net")
        assert [x.jira_site for x in c.sites] == ["example", "acme"]

    def test_an_explicit_slug_applies_to_the_primary_site_only(self):
        c = s(jira_url="https://jira.example.com", jira_site="example",
              jira_urls="https://acme.atlassian.net")
        assert [x.jira_site for x in c.sites] == ["example", "acme"]

    def test_only_jira_urls_is_enough(self):
        c = s(jira_url="", jira_urls="https://acme.atlassian.net")
        assert [x.jira_site for x in c.sites] == ["acme"]
        c.require_credentials()
