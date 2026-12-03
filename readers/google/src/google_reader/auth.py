"""Keyless Workspace user impersonation.

No service account key exists anywhere in this system, and none is needed.
Google's domain-wide delegation guidance is explicit about this:

    "Using service account keys is not necessary to perform domain-wide
     delegation. Use the signJwt API instead."

The flow, for each mailbox:

    1. The runtime identity (mailgraph-runner@, attached to Cloud Run) asks
       IAM Credentials to sign a JWT *as* mail-reader@. The runner never
       holds mail-reader's private key — it only holds the IAM permission
       roles/iam.serviceAccountTokenCreator on that one service account.
    2. The signed JWT asserts sub=<mailbox>, which is the impersonation.
    3. That JWT is exchanged at the Google token endpoint for an access
       token scoped to a single mailbox for at most one hour.

Every signJwt call lands in Cloud Audit Logs as a data_access entry carrying
the caller AND the full claim set built below — so `sub` (the mailbox) and the
requested scope are both recorded, automatically. Nothing configures this:
iamcredentials does not support service-level audit config, and these logs
cannot be disabled.

That is the "who read whose mailbox, when" trail the DPIA relies on, which is
why this module deliberately routes *all* mailbox access through signJwt —
there is no other code path to a Gmail token, so there is no unaudited path.
The log line in token_for() is supplementary; the audit log is authoritative
and does not depend on this process's log level.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass

import google.auth
import httpx
import structlog
from google.auth.transport.requests import Request as GoogleAuthRequest

log = structlog.get_logger(__name__)

TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
IAM_CREDENTIALS_HOST = "https://iamcredentials.googleapis.com"

# Google caps assertion lifetime at one hour.
_ASSERTION_LIFETIME = 3600
# Refresh once 90% of the token's life is gone, so a long batch never
# fails mid-flight on an expiry we could have seen coming.
_REFRESH_AT = 0.9


class ImpersonationError(RuntimeError):
    """Raised when a mailbox token could not be minted.

    Distinguished from Gmail API errors because the remedies differ: this is
    almost always an IAM or domain-wide-delegation problem, not a mailbox one.
    """


@dataclass(frozen=True)
class AccessToken:
    value: str
    expires_at: float

    @property
    def stale(self) -> bool:
        remaining = self.expires_at - time.time()
        return remaining <= _ASSERTION_LIFETIME * (1 - _REFRESH_AT)


class Impersonator:
    """Mints short-lived, per-mailbox Gmail access tokens.

    One instance per process. Tokens are cached per (subject, scopes) and
    guarded by a per-key lock so that N concurrent workers on the same
    mailbox produce one token, not N.
    """

    def __init__(self, reader_sa_email: str, client: httpx.AsyncClient) -> None:
        self._reader_sa = reader_sa_email
        self._client = client
        self._cache: dict[tuple[str, tuple[str, ...]], AccessToken] = {}
        self._locks: dict[tuple[str, tuple[str, ...]], asyncio.Lock] = {}
        self._ambient: google.auth.credentials.Credentials | None = None
        self._ambient_lock = asyncio.Lock()

    # -- ambient (runner) credentials -------------------------------------

    async def _runner_token(self) -> str:
        """Bearer token for the runtime identity itself.

        On Cloud Run this is the attached service account via the metadata
        server; locally it is the developer's ADC. google-auth is sync, so
        the refresh is pushed to a thread.
        """
        async with self._ambient_lock:
            if self._ambient is None:
                creds, _ = await asyncio.to_thread(
                    google.auth.default,
                    scopes=["https://www.googleapis.com/auth/cloud-platform"],
                )
                self._ambient = creds
            if not self._ambient.valid:
                await asyncio.to_thread(self._ambient.refresh, GoogleAuthRequest())
            token = self._ambient.token
        if not token:
            raise ImpersonationError("could not obtain a token for the runtime identity")
        return token

    # -- signing ----------------------------------------------------------

    async def _sign_jwt(self, claims: dict[str, object]) -> str:
        """Have IAM Credentials sign a claim set as the reader SA."""
        url = (
            f"{IAM_CREDENTIALS_HOST}/v1/projects/-/serviceAccounts/"
            f"{self._reader_sa}:signJwt"
        )
        runner_token = await self._runner_token()
        resp = await self._client.post(
            url,
            headers={"Authorization": f"Bearer {runner_token}"},
            json={"payload": json.dumps(claims)},
        )
        if resp.status_code == 403:
            raise ImpersonationError(
                f"runtime identity lacks roles/iam.serviceAccountTokenCreator on "
                f"{self._reader_sa} (or the IAM Credentials API is disabled): "
                f"{resp.text[:400]}"
            )
        if resp.status_code >= 400:
            raise ImpersonationError(f"signJwt failed [{resp.status_code}]: {resp.text[:400]}")
        return resp.json()["signedJwt"]

    async def _exchange(
        self, signed_jwt: str, subject: str, scopes: list[str]
    ) -> AccessToken:
        resp = await self._client.post(
            TOKEN_ENDPOINT,
            data={"grant_type": JWT_BEARER_GRANT, "assertion": signed_jwt},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code >= 400:
            body = resp.text[:400]
            # unauthorized_client means Google will not let this service account
            # impersonate. Authorisation comes from the domain-wide delegation
            # entry, so name that — the raw error points nowhere and we lost an
            # afternoon to it once already.
            if "unauthorized_client" in body:
                raise ImpersonationError(
                    f"token exchange rejected for {subject}: the reader service "
                    f"account is probably not authorised for these scopes under "
                    f"domain-wide delegation. Check Admin console -> Security -> "
                    f"Access and data control -> API controls -> Domain-wide "
                    f"delegation: the entry for {self._reader_sa}'s numeric client "
                    f"ID must list every scope requested here "
                    f"({' '.join(sorted(scopes))}). Raw: {body}"
                )
            raise ImpersonationError(
                f"token exchange failed for {subject} [{resp.status_code}]: {body}"
            )

        payload = resp.json()
        return AccessToken(
            value=payload["access_token"],
            expires_at=time.time() + int(payload.get("expires_in", _ASSERTION_LIFETIME)),
        )

    # -- public -----------------------------------------------------------

    async def token_for(self, subject: str, scopes: list[str]) -> str:
        """Return a cached-or-fresh access token acting as `subject`."""
        key = (subject, tuple(sorted(scopes)))

        cached = self._cache.get(key)
        if cached and not cached.stale:
            return cached.value

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Re-check: another waiter may have refreshed while we queued.
            cached = self._cache.get(key)
            if cached and not cached.stale:
                return cached.value

            now = int(time.time())
            claims = {
                "iss": self._reader_sa,
                "sub": subject,
                "scope": " ".join(sorted(scopes)),
                "aud": TOKEN_ENDPOINT,
                "iat": now,
                "exp": now + _ASSERTION_LIFETIME,
            }
            signed = await self._sign_jwt(claims)
            token = await self._exchange(signed, subject, sorted(scopes))
            self._cache[key] = token
            log.debug("minted mailbox token", subject=subject, scopes=sorted(scopes))
            return token.value

    def forget(self, subject: str, scopes: list[str]) -> None:
        """Drop a cached token, e.g. after a 401 that should not be retried blind."""
        self._cache.pop((subject, tuple(sorted(scopes))), None)
