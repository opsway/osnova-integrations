"""Settings, from the service's environment (deploy/40_deploy.sh sets them)."""

from __future__ import annotations

from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import support


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    # OSNOVA's Mind: its ingest API (one organization per deployment, so none in the path) and
    # the deployment's token (from Secret Manager, mounted as an environment variable; never
    # logged).
    mind_url: str = "https://app.os-nova.ai/mind"
    mind_token: str = ""
    # The organization's instance in uids (email:<instance>:<address>). No default: the deploy
    # sets it, and the next two, from its settings.
    instance: str
    # GitHub: the Jira site a cited issue key belongs to (jira:<site>:issue:<KEY>,
    # jira-sync's uids), and the domains a commit author's address must be on to be a person
    # Mind knows by address rather than by GitHub account.
    jira_site: str
    org_domains: str
    # Pub/Sub's push: the service account that signs it, and the audience it names.
    push_service_account: str = ""
    push_audience: str = ""
    # Older than this, a record is history: Mind remembers it, waking nobody.
    live_hours: int = 24
    # ORC's org tokens: what becomes of an alert about a token that a newer token
    # on the same environment outlives (`newer_token`), which has probably been rotated already.
    # "low": sent with a low importance (`orc.SUPERSEDED_IMPORTANCE`); "drop": not sent at all.
    orc_superseded_tokens: Literal["low", "drop"] = "low"
    # OSNOVA support tickets to the client's own Mind (support.py): the clients,
    # each `<key>:<domain>:<secret>`, comma-separated, and the Jira project the tickets are in
    # (on `jira_site`). Each client's token is its own variable, `SUPPORT_MIND_TOKEN_<KEY>`.
    support_instances: str = ""
    support_project: str = "OSNOVA"
    # Seconds one client's Mind may take; clients are sent to at once, so this bounds the push.
    support_timeout: float = 20

    @property
    def domains(self) -> tuple[str, ...]:
        return tuple(d.strip().lower() for d in self.org_domains.split(",") if d.strip())

    @property
    def support_clients(self) -> dict[str, support.Client]:
        return support.parse(self.support_instances, self.instance)

    @model_validator(mode="after")
    def _clients(self) -> Settings:
        # A wrong list stops the service at start, not at the first push.
        support.parse(self.support_instances, self.instance)
        return self

    @field_validator("mind_token")
    @classmethod
    def _bare_token(cls, value: str) -> str:
        # A secret made with `--data-file` keeps the file's trailing newline, and a header
        # can't carry one: httpx refuses to send it at all.
        return value.strip()
