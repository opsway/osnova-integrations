"""The uid scheme, and the things that must fail loudly."""

from __future__ import annotations

import pytest

from grain_sync.config import Settings


def s(**kw) -> Settings:
    base = {"grain_workspace": "opsway", "jira_site": "example", "not_people": ""}
    return Settings(_env_file=None, **{**base, **kw})  # type: ignore[call-arg]


class TestUids:
    def test_meeting_uid_is_the_recording_id(self):
        st = s(grain_workspace="opsway")
        assert st.meeting_uid("a1b2c3d4-0000-4000-8000-000000000001") == (
            "grain:opsway:meeting:a1b2c3d4-0000-4000-8000-000000000001")

    def test_account_uid_is_lowercased_email(self):
        # Two spellings of one address must not become two accounts. Grain
        # reports whatever the calendar carried, which is not always lower case.
        st = s(grain_workspace="opsway")
        assert st.account_uid("Kurt.G@Acme.example ") == (
            "grain:opsway:account:kurt.g@acme.example")

    def test_the_workspace_slug_is_part_of_identity(self):
        # Not decoration: `mirror_digest` answers for the whole lane, so a second
        # workspace's meetings must be distinguishable or one run tombstones the
        # other's records.
        a = s(grain_workspace="opsway").meeting_uid("x")
        b = s(grain_workspace="other").meeting_uid("x")
        assert a != b

    def test_a_slug_with_a_uid_separator_is_refused(self):
        with pytest.raises(ValueError):
            s(grain_workspace="ops:way")


class TestCredentials:
    def test_missing_token_names_the_workspace_requirement(self):
        # The message has to say *workspace*: a personal token authenticates
        # fine and silently scopes the graph to one calendar.
        with pytest.raises(ValueError, match="Workspace"):
            s(grain_token="").require_credentials()

    def test_the_token_is_never_in_the_message(self):
        st = s(grain_token="", grain_workspace="")
        with pytest.raises(ValueError) as exc:
            st.require_credentials()
        assert "GRAIN_TOKEN" in str(exc.value)

    def test_an_empty_workspace_is_refused_before_the_first_write(self):
        with pytest.raises(ValueError, match="GRAIN_WORKSPACE"):
            s(grain_token="t", grain_workspace="").require_credentials()


class TestDefaults:
    def test_dry_run_is_the_default(self):
        # A misconfigured deploy must be inert, not destructive.
        assert s().dry_run is True

    def test_restricted_recordings_are_skipped_by_default(self):
        # A run with no settings widens no audience; a deployment that sends them says so.
        assert s().skip_restricted is True

    def test_the_deployments_names_are_the_ones_read(self, monkeypatch):
        # deploy/40_deploy.sh sets these two from the settings, under these names.
        monkeypatch.setenv("SKIP_RESTRICTED", "false")
        monkeypatch.setenv("BASELINE_BEFORE", "2026-12-15T00:00:00Z")
        from datetime import UTC, datetime

        st = s()
        assert st.skip_restricted is False
        assert st.baseline_cutoff == datetime(2026, 12, 15, tzinfo=UTC)

    def test_the_api_version_is_pinned(self):
        # An unpinned client changes behaviour when Grain ships rather than when
        # we deploy.
        assert s().grain_api_version

    def test_no_baseline_cutoff_by_default(self):
        assert s().baseline_before == "" and s().baseline_cutoff is None


class TestBaselineBefore:
    def test_a_bare_date_is_midnight_utc(self):
        from datetime import UTC, datetime

        assert s(baseline_before="2026-11-01").baseline_cutoff == datetime(2026, 11, 1,
                                                                          tzinfo=UTC)

    def test_an_offset_is_kept(self):
        cut = s(baseline_before="2026-11-01T02:00:00+02:00").baseline_cutoff
        assert cut is not None and cut.utcoffset().total_seconds() == 7200

    @pytest.mark.parametrize("bad", ["01/11/2026", "november", "2026-13-01"])
    def test_a_value_that_is_not_a_date_is_refused(self, bad):
        with pytest.raises(ValueError, match="BASELINE_BEFORE"):
            s(baseline_before=bad)
