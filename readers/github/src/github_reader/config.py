"""Environment-driven settings.

The App's private key and webhook secret come from Secret Manager at startup, never
from the service definition: env vars are readable by anyone who can describe the
revision.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # This service's own project: Secret Manager, logging, Cloud Run.
    project_id: str

    # The topic lives beside the connector, in its project: the
    # reader may publish to it and do nothing else there.
    topic_project_id: str
    events_topic: str = "github-ingested"

    # The GitHub host in uids (github:<host>:…), as sync/github wrote them.
    github_host: str = "github.com"
    api_url: str = "https://api.github.com"

    # The one account this reader serves. A valid signature proves a delivery came
    # from *our App*, not from *our organization*: if the App were ever installed
    # elsewhere, its deliveries would be signed with the same secret. Anything from
    # another account is refused. No default: the deploy sets it from its settings.
    expected_account: str

    # The GitHub App. Its id is not a secret.
    app_id: str = ""

    # Secret Manager resource names, versioned paths. Values are fetched at startup.
    webhook_secret_name: str = ""
    private_key_name: str = ""

    # Direct values for local development only.
    webhook_secret: str = ""
    private_key: str = ""

    # The organization's mail domains: a member's verified-domain address on one of
    # these is the address Mind knows them by (email:<instance>:<address>). No default.
    org_domains: str

    # People GitHub can't name by a verified-domain address: "login=address,…".
    # Applied over the directory, so it also corrects it.
    login_emails: str = ""

    # How often the member directory is read again. Members change rarely; a new
    # colleague is known by login until the next read.
    members_refresh_seconds: int = 6 * 3600

    # Ceiling on a delivery. The body is buffered to verify its HMAC, so on a public
    # endpoint an unbounded body is a memory DoS. GitHub caps payloads at 25 MB.
    max_body_bytes: int = 26_214_400

    # A record over this is gzipped before publishing (the connector decompresses
    # on the `content_encoding` attribute, as it does for the email reader's).
    gzip_over_bytes: int = 64_000

    log_level: str = "INFO"

    @property
    def events_topic_path(self) -> str:
        return f"projects/{self.topic_project_id}/topics/{self.events_topic}"

    @property
    def domains(self) -> tuple[str, ...]:
        return tuple(d.strip().lower() for d in self.org_domains.split(",") if d.strip())

    @property
    def fixed_emails(self) -> dict[str, str]:
        pairs = (p.split("=", 1) for p in self.login_emails.split(",") if "=" in p)
        return {login.strip().lower(): email.strip().lower() for login, email in pairs}


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
