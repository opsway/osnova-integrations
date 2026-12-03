"""The diff, and the two ways it could destroy the corpus."""

from __future__ import annotations

from grain_sync import reconcile


def held(uid: str, version: str | None = None, deleted: bool = False) -> dict:
    return {"uid": uid, "version": version, "label": "Meeting", "deleted": deleted}


M = "grain:opsway:meeting:"


class TestVersion:
    def test_it_is_stable_across_list_order(self):
        # Grain assembles participants and tags in whatever order it likes. A
        # re-ordered list is not an edit, and treating it as one is a full sync
        # wearing an incremental costume.
        a = reconcile.version_of({"attendee_uids": ["b", "a"], "tags": ["x", "y"]})
        b = reconcile.version_of({"attendee_uids": ["a", "b"], "tags": ["y", "x"]})
        assert a == b

    def test_it_moves_when_a_stored_field_changes(self):
        a = reconcile.version_of({"name": "TUV"})
        b = reconcile.version_of({"name": "TUV weekly"})
        assert a != b

    def test_it_is_short_and_hex(self):
        v = reconcile.version_of({"name": "x"})
        assert len(v) == 16 and int(v, 16) >= 0


class TestCompare:
    def test_new_and_changed_are_both_stale(self):
        diff = reconcile.compare(
            {f"{M}1": "aaa", f"{M}2": "bbb"},
            [held(f"{M}2", "old")],
        )
        assert diff.stale == [f"{M}1", f"{M}2"]
        assert diff.unchanged == 0

    def test_an_unchanged_digest_is_skipped(self):
        diff = reconcile.compare({f"{M}1": "aaa"}, [held(f"{M}1", "aaa")])
        assert diff.stale == [] and diff.unchanged == 1

    def test_absent_from_a_full_listing_is_gone(self):
        diff = reconcile.compare({}, [held(f"{M}1", "aaa")])
        assert diff.gone == [f"{M}1"]

    def test_absent_from_a_windowed_listing_is_not_gone(self):
        # SINCE bounds what was asked about. The back catalogue was not asked
        # about, so nothing was learned about it — and tombstoning it would be
        # idempotent, quiet and irreversible in effect.
        diff = reconcile.compare({}, [held(f"{M}1", "aaa")], windowed=True)
        assert diff.gone == []

    def test_an_already_tombstoned_meeting_is_not_gone_again(self):
        # The write is idempotent; the announcement is not. Without this every
        # run publishes the same deletion forever.
        diff = reconcile.compare({}, [held(f"{M}1", "aaa", deleted=True)])
        assert diff.gone == []

    def test_another_workspace_is_never_a_deletion(self):
        diff = reconcile.compare(
            {}, [held("grain:other:meeting:1", "aaa")], workspaces={"opsway"})
        assert diff.gone == [] and diff.foreign == 1

    def test_an_account_uid_is_never_a_deletion(self):
        # Only meetings are projected, so only meetings can be missing from the
        # projection. A participant who stops appearing in new meetings has not
        # stopped existing.
        diff = reconcile.compare(
            {}, [{"uid": "grain:opsway:account:a@b.c", "version": None,
                  "label": "Account"}])
        assert diff.gone == []
