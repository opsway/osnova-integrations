"""OSNOVA support tickets into the client's own Mind.

A client's admin files a ticket through OSNOVA support: an issue in
Jira project OSNOVA on OpsWay's site, labelled `osnova-<key>` for the client's instance. When
OpsWay comments on it, moves it or reassigns it, jira-sync publishes it on `jira-changed` like
any other issue; a second push subscription, `jira-changed-support`, brings every envelope here
too, and this module decides which client instances, if any, it is for.

- **Which tickets**: an issue of project `SUPPORT_PROJECT` on `JIRA_SITE`, labelled
  `osnova-<key>` with `<key>` a configured client instance. A comment or a change carries its
  issue's labels beside its record (`issue_labels`). The deployment's own
  instance (`INSTANCE`) is never a client here: its Mind gets every issue through
  `jira-changed-osnova`.
- **The event** is the one `jira.py` makes for OpsWay's Mind, with the same uids
  (`jira:<site>:issue|project|comment|change:…`), title and text, but its people by name only:
  every Jira account on these tickets is OpsWay's (a client files as support's own account and
  never has one of its own), and support names OpsWay's people by display name, never email. So
  no address Jira gives for a person reaches a client's Mind, in its people, title or summary.
  A comment's text goes as written: an address someone typed in it (a signature, support's own
  "Reported by" header) goes with it.
- **Where**: `https://<domain>/mind/v1/observe`, with that instance's Mind token, read from the
  environment variable `SUPPORT_MIND_TOKEN_<KEY>` (a Secret Manager secret per instance, mounted
  by deploy/40_deploy.sh). Never logged.

`SUPPORT_INSTANCES` lists the clients, comma-separated, each `<key>:<domain>:<secret>`: the
instance's key (its label's suffix), its OSNOVA's host, and the Secret Manager secret holding its
Mind token (the deploy scripts read the secret's name; the service reads only the variable).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

LABEL_PREFIX = "osnova-"
# The support key rule: 2 to 16 of a-z, 0-9 and -.
KEY = re.compile(r"^[a-z0-9-]{2,16}$")
# A host name, no scheme, port or path: the token goes to this host and nowhere else.
DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
# Secret Manager's own rule for a secret's id.
SECRET = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
KINDS = ("issue", "comment", "change")


@dataclass(frozen=True)
class Client:
    key: str
    domain: str
    secret: str

    @property
    def mind_url(self) -> str:
        return f"https://{self.domain}/mind"

    @property
    def token_env(self) -> str:
        return token_env(self.key)


def token_env(key: str) -> str:
    """The environment variable holding a client's Mind token."""
    return "SUPPORT_MIND_TOKEN_" + key.upper().replace("-", "_")


def parse(raw: str, own: str) -> dict[str, Client]:
    """`SUPPORT_INSTANCES` as clients by key. Raises ValueError, naming the entry, when one is
    malformed or is `own`, the deployment's own instance (its Mind hears these tickets through
    `/push/jira` already): a service with a wrong list should not start (Cloud Run keeps the
    last good revision serving)."""
    clients: dict[str, Client] = {}
    for entry in (e.strip() for e in raw.split(",")):
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) != 3:
            raise ValueError(f"SUPPORT_INSTANCES: {entry!r} is not <key>:<domain>:<secret>")
        key, domain, secret = (p.strip() for p in parts)
        domain = domain.lower()
        if not KEY.match(key):
            raise ValueError(f"SUPPORT_INSTANCES: {key!r} is not an instance key")
        if key == own:
            raise ValueError(
                f"SUPPORT_INSTANCES: {own!r} is this deployment's own Mind, which gets every "
                "issue through /push/jira"
            )
        if key in clients:
            raise ValueError(f"SUPPORT_INSTANCES: {key!r} is listed twice")
        if not DOMAIN.match(domain):
            raise ValueError(f"SUPPORT_INSTANCES: {domain!r} is not a host name")
        if not SECRET.match(secret):
            raise ValueError(f"SUPPORT_INSTANCES: {secret!r} is not a secret's name")
        clients[key] = Client(key, domain, secret)
    return clients


def token(client: Client, environ: Mapping[str, str] | None = None) -> str:
    """A client's Mind token, bare (a secret made from a file keeps its newline), or ''."""
    return ((environ if environ is not None else os.environ).get(client.token_env) or "").strip()


def ticket(envelope: dict) -> tuple[str, str, list[str]] | None:
    """An envelope's site, issue key and the issue's labels; None for any other kind."""
    kind = envelope.get("kind")
    if kind not in KINDS:
        return None
    uid = envelope.get("uid") or ""
    parts = uid.split(":")
    if len(parts) < 4 or parts[0] != "jira":
        return None
    r = envelope.get("record") or {}
    if kind == "issue":
        key = r.get("key") or parts[3]
        labels = r.get("labels")
    else:
        # A comment's and a change's uid name their issue: jira:<site>:comment:<KEY>:<id>.
        key = r.get("issue_key") or parts[3]
        labels = envelope.get("issue_labels")
    return parts[1], key, [str(x) for x in labels or []]


def targets(envelope: dict, site: str, project: str, clients: Mapping[str, Client]) -> list[str]:
    """The client instances an envelope is for: its issue is in `project` on `site` and
    labelled `osnova-<key>` for a configured client. Each once, in the labels' order."""
    found = ticket(envelope)
    if not found:
        return []
    on, key, labels = found
    if on != site or key.split("-", 1)[0] != project:
        return []
    wanted = [label[len(LABEL_PREFIX) :] for label in labels if label.startswith(LABEL_PREFIX)]
    return [k for k in dict.fromkeys(wanted) if k in clients]


def without_addresses(envelope: dict) -> dict:
    """The envelope with no person's address: `jira.py` then names everyone by name, in the
    title and summary as in its people."""
    people = envelope.get("people") or {}
    return {
        **envelope,
        "people": {
            uid: {k: v for k, v in (who or {}).items() if k != "email"}
            for uid, who in people.items()
        },
    }


def for_client(event: dict) -> dict:
    """An event's people as names only: OpsWay's accounts are no client's people, so they carry
    no uid (no address, no direct ask); someone without a name is left out."""
    people = [
        {"name": p["name"], "part": p["part"]} for p in event.get("people") or [] if p.get("name")
    ]
    out = {k: v for k, v in event.items() if k != "people"}
    return {**out, "people": people} if people else out
