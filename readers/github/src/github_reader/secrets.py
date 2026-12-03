"""Secret Manager access.

The App's private key and webhook secret are fetched at startup rather than set as
environment variables on the service, because env vars are readable by anyone who
can describe the revision.
"""

from __future__ import annotations

import asyncio

import structlog

log = structlog.get_logger(__name__)


async def fetch(resource_name: str) -> str:
    """Read a secret payload. `resource_name` is the full versioned path:
    projects/<p>/secrets/<name>/versions/latest
    """
    from google.cloud import secretmanager

    def _do() -> str:
        client = secretmanager.SecretManagerServiceClient()
        resp = client.access_secret_version(request={"name": resource_name})
        return resp.payload.data.decode("utf-8").strip()

    return await asyncio.to_thread(_do)


async def resolve(direct: str, resource_name: str, label: str) -> str:
    """Prefer Secret Manager; fall back to a directly-supplied value.

    The direct value exists for local development. In a deployed environment it
    should be empty and the Secret Manager name used — startup logs which path
    was taken so a misconfiguration is visible rather than silent.
    """
    if resource_name:
        value = await fetch(resource_name)
        log.info("secret loaded from Secret Manager", secret=label)
        return value
    if direct:
        log.warning(
            "secret supplied directly, not via Secret Manager",
            secret=label,
            hint="acceptable locally; in deployment set the *_NAME variable instead",
        )
        return direct
    raise RuntimeError(f"no value for {label}: set its Secret Manager name")
