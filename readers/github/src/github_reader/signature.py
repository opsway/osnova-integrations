"""GitHub webhook signature verification.

The service is public and unauthenticated at the platform layer, because GitHub
POSTs from the internet and cannot present a Google OIDC token. So this check is
the only thing between the internet and the topic.

- **The raw bytes.** The HMAC covers exactly what GitHub sent; parsed and
  re-serialised JSON would not match.
- **Constant time.** `==` on an HMAC leaks timing.
- **No freshness window.** GitHub signs no timestamp, so a captured delivery can
  be replayed for as long as the secret lives. What it would replay is an event
  Mind already has: every event id the connector builds is the fact's own (a
  commit sha, a review id, a run attempt), so a replay is the same id, ignored.
"""

from __future__ import annotations

import hashlib
import hmac

HEADER = "X-Hub-Signature-256"
PREFIX = "sha256="


class SignatureError(Exception):
    """Not from GitHub. Carries a coarse reason, logged and never echoed."""


def expected_signature(secret: str, raw_body: bytes) -> str:
    return PREFIX + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


def verify(secret: str, signature: str | None, raw_body: bytes) -> None:
    """Raise SignatureError unless GitHub signed this body with our secret."""
    if not secret:
        # Refusing everything is the right failure for a missing secret; accepting
        # everything would turn a config mistake into an open endpoint.
        raise SignatureError("no webhook secret configured")
    if not signature:
        raise SignatureError("missing signature header")
    # As bytes: compare_digest refuses a str with non-ASCII in it, which an unsigned caller
    # can send, and that must be a 401, not a 500.
    if not hmac.compare_digest(expected_signature(secret, raw_body).encode(),
                               signature.encode("utf-8", "surrogateescape")):
        raise SignatureError("signature mismatch")
