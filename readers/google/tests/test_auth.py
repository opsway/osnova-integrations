"""The keyless impersonation chain.

The property being protected: no service account key is ever loaded, and every
mailbox token is minted via IAM Credentials signJwt so that each access lands
in Cloud Audit Logs.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx

from google_reader.auth import TOKEN_ENDPOINT, ImpersonationError, Impersonator

READER = "mail-reader@test-ident.iam.gserviceaccount.com"
SIGN_URL = f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{READER}:signJwt"


@pytest.fixture
def fake_adc():
    """Ambient credentials, as Cloud Run's metadata server would provide."""
    creds = MagicMock()
    creds.valid = True
    creds.token = "runner-ambient-token"
    with patch("google.auth.default", return_value=(creds, "test-ident")):
        yield creds


@pytest.fixture
async def impersonator(fake_adc):
    async with httpx.AsyncClient() as client:
        yield Impersonator(READER, client)


@respx.mock
async def test_claim_set_is_correct(impersonator):
    captured: dict = {}

    def sign(request):
        # signJwt takes the claim set as a JSON *string* in the payload field.
        payload = json.loads(request.content)["payload"]
        captured.update(json.loads(payload))
        return httpx.Response(200, json={"signedJwt": "signed.jwt.value"})

    respx.post(SIGN_URL).mock(side_effect=sign)
    respx.post(TOKEN_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    )

    await impersonator.token_for("alice@example.com", ["scope-a", "scope-b"])

    assert captured["iss"] == READER
    assert captured["sub"] == "alice@example.com", "sub carries the impersonation"
    assert captured["aud"] == TOKEN_ENDPOINT
    assert captured["scope"] == "scope-a scope-b"
    # Google caps assertion lifetime at one hour.
    assert captured["exp"] - captured["iat"] == 3600


@respx.mock
async def test_uses_runner_identity_to_sign_never_a_key(impersonator):
    """The signing request must be authorised by ambient creds, not a key file."""
    route = respx.post(SIGN_URL).mock(
        return_value=httpx.Response(200, json={"signedJwt": "s.j.v"})
    )
    respx.post(TOKEN_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    )

    await impersonator.token_for("bob@example.com", ["scope-a"])

    assert route.call_count == 1
    assert route.calls[0].request.headers["authorization"] == "Bearer runner-ambient-token"


@respx.mock
async def test_token_is_cached_per_subject(impersonator):
    sign = respx.post(SIGN_URL).mock(
        return_value=httpx.Response(200, json={"signedJwt": "s.j.v"})
    )
    respx.post(TOKEN_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    )

    for _ in range(5):
        await impersonator.token_for("alice@example.com", ["scope-a"])

    assert sign.call_count == 1, "token cache is not working; every call re-signed"


@respx.mock
async def test_different_subjects_do_not_share_tokens(impersonator):
    respx.post(SIGN_URL).mock(return_value=httpx.Response(200, json={"signedJwt": "s.j.v"}))
    tokens = iter(["token-alice", "token-bob"])
    respx.post(TOKEN_ENDPOINT).mock(
        side_effect=lambda request: httpx.Response(
            200, json={"access_token": next(tokens), "expires_in": 3600}
        )
    )

    a = await impersonator.token_for("alice@example.com", ["s"])
    b = await impersonator.token_for("bob@example.com", ["s"])

    assert a != b, "one mailbox's token was reused for another mailbox"


@respx.mock
async def test_concurrent_requests_mint_one_token(impersonator):
    """N workers on one mailbox must not produce N signJwt calls."""
    import asyncio

    sign = respx.post(SIGN_URL).mock(
        return_value=httpx.Response(200, json={"signedJwt": "s.j.v"})
    )
    respx.post(TOKEN_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    )

    await asyncio.gather(
        *(impersonator.token_for("alice@example.com", ["s"]) for _ in range(20))
    )

    assert sign.call_count == 1


@respx.mock
async def test_missing_token_creator_role_gives_actionable_error(impersonator):
    respx.post(SIGN_URL).mock(return_value=httpx.Response(403, text="PERMISSION_DENIED"))

    with pytest.raises(ImpersonationError, match="serviceAccountTokenCreator"):
        await impersonator.token_for("alice@example.com", ["s"])


@respx.mock
async def test_unauthorized_client_points_at_domain_wide_delegation(impersonator):
    """The raw Google error is opaque. The message must name the real cause.

    Authorisation comes from the DWD entry, so the message must send you there —
    an earlier version blamed the Marketplace install and cost an afternoon.
    It must also echo the requested scopes, since a DWD entry missing one scope
    fails identically to one missing entirely.
    """
    respx.post(SIGN_URL).mock(return_value=httpx.Response(200, json={"signedJwt": "s.j.v"}))
    respx.post(TOKEN_ENDPOINT).mock(
        return_value=httpx.Response(401, json={"error": "unauthorized_client"})
    )

    with pytest.raises(ImpersonationError) as exc:
        await impersonator.token_for("alice@example.com", ["scope-b", "scope-a"])

    msg = str(exc.value)
    assert "Domain-wide delegation" in msg
    assert READER in msg, "must name which service account needs the DWD entry"
    assert "scope-a scope-b" in msg, "must echo the scopes the entry has to cover"


@respx.mock
async def test_forget_drops_a_dead_token(impersonator):
    sign = respx.post(SIGN_URL).mock(
        return_value=httpx.Response(200, json={"signedJwt": "s.j.v"})
    )
    respx.post(TOKEN_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    )

    await impersonator.token_for("alice@example.com", ["s"])
    impersonator.forget("alice@example.com", ["s"])
    await impersonator.token_for("alice@example.com", ["s"])

    assert sign.call_count == 2
