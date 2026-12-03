"""What is published for one delivery: GitHub's payload as sent, and what it doesn't say.

    {"delivery": "<X-GitHub-Delivery>", "event": "<X-GitHub-Event>",
     "received_at": "<ISO 8601>", "host": "github.com",
     "people": {login: {email?, name?}}, "ci": {…} | null,
     "pulls": [{number, state, …}] | null,      a push to a feature branch only
     "held_seconds": 120,                       a push that created a branch, held
     "commits": [{id, message, url, author}] | null,   a pull request opened, only
     "payload": <the delivery's body, byte for byte>}

`pulls`, `held_seconds` and `commits` are absent from every other record (pulls.py).

The payload is spliced in as the bytes GitHub signed rather than parsed and dumped
again, so what the connector reads is exactly what GitHub sent. No field is dropped
or renamed here: what is news is the connector's call.
"""

from __future__ import annotations

import json
from typing import Any


def accounts_of(payload: dict) -> set[str]:
    """Every account a delivery names: its organization, its repository's owner and the
    installation's account, lower case. Empty for deliveries about no account."""
    found: set[str] = set()
    for path in (("organization", "login"), ("repository", "owner", "login"),
                 ("installation", "account", "login")):
        node: Any = payload
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, str) and node:
            found.add(node.lower())
    return found


def logins_in(payload: Any) -> set[str]:
    """Every person a payload names: user objects (`login`) and commit authors
    (`username`), wherever they sit."""
    found: set[str] = set()
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if isinstance(node.get("login"), str) and "type" in node:
                found.add(node["login"])
            if isinstance(node.get("username"), str) and "email" in node:
                found.add(node["username"])
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend(v for v in node if isinstance(v, (dict, list)))
    return found


def build(*, delivery: str, event: str, received_at: str, host: str, people: dict,
          ci: dict | None, raw_payload: bytes, **context: Any) -> bytes:
    """The record's bytes. `raw_payload` must already have parsed as JSON. `context`: the
    fields only some records carry (`pulls`, `held_seconds`, `commits`)."""
    head = json.dumps({"delivery": delivery, "event": event, "received_at": received_at,
                       "host": host, "people": people, "ci": ci, **context})
    return head[:-1].encode() + b', "payload": ' + raw_payload + b"}"
