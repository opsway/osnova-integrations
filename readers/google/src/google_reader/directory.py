"""Directory sync — the new-hire and departure trigger.

Domain-wide delegation covers a new account the moment it is created, but *this*
service still has to notice it, decide whether it is in scope, and register a
watch. There is no reliable push for account or OU changes, so this diffs Admin
SDK users.list against the state store daily.

Note that discovery is not inclusion: with an allowlist configured, a newly
discovered account is recorded as excluded unless its address is on the list.

The same pass handles departures (suspended accounts) and opt-outs (accounts
that have moved into an excluded OU).

Note this is the one place a different scope is used, and it is impersonating
a super admin rather than the mailbox owner — Directory reads require it.
The scope is read-only and covers users only.
"""

from __future__ import annotations

import structlog

from .auth import Impersonator
from .config import DIRECTORY_SCOPE, Settings
from .state import StateStore

log = structlog.get_logger(__name__)

DIRECTORY_API = "https://admin.googleapis.com/admin/directory/v1"


class DirectorySync:
    def __init__(
        self,
        impersonator: Impersonator,
        http,
        state: StateStore,
        settings: Settings,
    ) -> None:
        self._imp = impersonator
        self._http = http
        self._state = state
        self._settings = settings

    async def _list_users(self) -> list[dict]:
        token = await self._imp.token_for(
            self._settings.directory_admin_email, [DIRECTORY_SCOPE]
        )
        users: list[dict] = []
        page_token: str | None = None

        while True:
            params = {
                "domain": self._settings.workspace_domain,
                "maxResults": "500",
                "projection": "full",
                # Suspended accounts are included so departures are detected.
            }
            if page_token:
                params["pageToken"] = page_token

            resp = await self._http.get(
                f"{DIRECTORY_API}/users",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"directory list failed [{resp.status_code}]: {resp.text[:400]}"
                )
            data = resp.json()
            users.extend(data.get("users") or [])
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return users

    async def sync(self) -> dict:
        users = await self._list_users()

        counts = {
            "total": len(users),
            "active": 0,
            "excluded": 0,
            "suspended": 0,
            "new": 0,
        }
        new_mailboxes: list[str] = []
        # Mailboxes that were being watched and have just fallen out of scope.
        # Their Gmail watch must be stopped explicitly: leaving it registered
        # means Gmail keeps pushing for up to 7 days. We would refuse to read
        # those notifications, but not delivering them at all is cleaner and
        # removes the window where a bug could act on one.
        newly_excluded: list[str] = []

        for u in users:
            email = (u.get("primaryEmail") or "").lower()
            if not email:
                continue

            ou = u.get("orgUnitPath")
            suspended = bool(u.get("suspended")) or bool(u.get("archived"))

            if suspended:
                status = "suspended"
                counts["suspended"] += 1
            elif self._settings.is_out_of_scope(email, ou):
                # Covers both the OU exclusion and the per-mailbox list. The
                # latter is how DIRECTORY_ADMIN_EMAIL stays readable to the
                # Directory API while its own mail is never touched.
                status = "excluded"
                counts["excluded"] += 1
            else:
                status = "active"
                counts["active"] += 1

            existing = await self._state.get(email)
            is_new = existing.history_id is None and existing.org_unit_path is None

            # Was in scope with a live watch, now isn't.
            if status == "excluded" and existing.status == "active" and existing.watch_expiry:
                newly_excluded.append(email)

            await self._state.upsert_identity(email, ou, status)

            if is_new and status == "active":
                counts["new"] += 1
                new_mailboxes.append(email)

        log.info(
            "directory sync",
            allowlist_mode=self._settings.allowlist_mode,
            allowlist_size=len(self._settings.monitored_mailbox_set),
            newly_excluded=len(newly_excluded),
            **counts,
        )
        return counts | {
            "new_mailboxes": new_mailboxes,
            "newly_excluded": newly_excluded,
        }
