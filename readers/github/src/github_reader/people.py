"""Who a GitHub login is, as Mind knows people.

Mind links people only by an identical uid, and mail, calendar and Grain name a
person `email:<instance>:<address>`. So a login is worth its work address: the
member's address on one of the organization's verified domains (GitHub returns
those to an App that may read members), or the explicit `LOGIN_EMAILS` list for
anyone GitHub can't name. A login neither knows stays a login; the connector names
it `github:<host>:account:<login>`.

The directory is read in the background (one GraphQL query, paged by a hundred) and
kept in memory; a delivery never waits on it. `LOGIN_EMAILS` is applied over it, so it
both adds people GitHub can't name and corrects an address it names wrongly.
"""

from __future__ import annotations

from collections.abc import Iterable


class Directory:
    def __init__(self, domains: Iterable[str], fixed: dict[str, str] | None = None) -> None:
        self._domains = tuple(d.lower() for d in domains)
        self._fixed = {k.lower(): v.lower() for k, v in (fixed or {}).items()}
        self._members: dict[str, dict] = {}

    @property
    def size(self) -> int:
        return len(self._members)

    def at_home(self, address: str | None) -> bool:
        """Whether an address is on one of the organization's domains."""
        address = (address or "").strip().lower()
        return any(address.endswith("@" + d) for d in self._domains)

    def load(self, members: Iterable[dict]) -> None:
        """Replace the directory with a fresh read (`GitHubApp.members`)."""
        loaded: dict[str, dict] = {}
        for m in members:
            login = (m.get("login") or "").lower()
            if not login:
                continue
            home = [e.lower() for e in m.get("organizationVerifiedDomainEmails") or []
                    if self.at_home(e)]
            loaded[login] = {
                **({"email": sorted(home)[0]} if home else {}),
                **({"name": m["name"]} if m.get("name") else {}),
            }
        self._members = loaded

    def lookup(self, logins: Iterable[str]) -> dict[str, dict]:
        """What is known of each login: `{login: {email?, name?}}`, the unknown left out."""
        out: dict[str, dict] = {}
        for login in {(x or "").lower() for x in logins} - {""}:
            known = dict(self._members.get(login) or {})
            if login in self._fixed:
                known["email"] = self._fixed[login]
            if known:
                out[login] = known
        return out
