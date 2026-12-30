"""Settings, from the service's environment (deploy/40_deploy.sh sets them)."""

from __future__ import annotations

from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import allowlist, orc, support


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
    # The GitHub App whose comments are news, by its name (osnova-deployment says on each pull
    # request where it is live). Every other bot's stay out; empty, every bot's do.
    commenting_app: str = ""
    # The GitHub workflows whose every green run is news, comma-separated, each
    # <owner>/<repository>/<file in .github/workflows>. Of any other, only a green after a red is.
    green_workflows: str = ""
    # Pub/Sub's push: the service account that signs it, and the audience it names.
    push_service_account: str = ""
    push_audience: str = ""
    # Older than this, a record is history: Mind remembers it, waking nobody.
    live_hours: int = 24
    # ORC's org tokens: what becomes of an alert about a token that a newer token
    # on the same environment outlives (`newer_token`), which has probably been rotated already.
    # "low": sent with a low importance (`orc.SUPERSEDED_IMPORTANCE`); "drop": not sent at all.
    orc_superseded_tokens: Literal["low", "drop"] = "low"
    # ORC task rooms that answered (orc.py, "A task room answered"): the OAuth client names whose
    # rooms ask their creator, comma-separated (the deploy sets it from its settings; the default
    # is OSNOVA core's own client, for a local run), and the
    # importance the event is sent with, so Mind spends no model call scoring it (a direct ask
    # does not depend on it).
    orc_task_clients: str = orc.TASK_CLIENTS_DEFAULT
    orc_task_importance: int = orc.TASK_IMPORTANCE_DEFAULT
    # OSNOVA support tickets to the client's own Mind (support.py): the clients,
    # each `<key>:<domain>:<secret>`, comma-separated, and the Jira project the tickets are in
    # (on `jira_site`). Each client's token is its own variable, `SUPPORT_MIND_TOKEN_<KEY>`.
    support_instances: str = ""
    support_project: str = "OSNOVA"
    # Seconds one client's Mind may take; clients are sent to at once, so this bounds the push.
    support_timeout: float = 20
    # A deployment for another OSNOVA instance (allowlist.py): the people whose records it
    # sends, comma-separated addresses; empty, every record (OpsWay's own deployment). And the
    # streams it takes, comma-separated (allowlist.STREAMS); empty, every one.
    mailboxes: str = ""
    streams: str = ""

    @property
    def domains(self) -> tuple[str, ...]:
        return tuple(d.strip().lower() for d in self.org_domains.split(",") if d.strip())

    @property
    def green_workflow_set(self) -> frozenset[str]:
        return frozenset(w.strip() for w in self.green_workflows.split(",") if w.strip())

    @property
    def task_clients(self) -> tuple[str, ...]:
        return tuple(c.strip() for c in self.orc_task_clients.split(",") if c.strip())

    @property
    def support_clients(self) -> dict[str, support.Client]:
        return support.parse(self.support_instances, self.instance)

    @property
    def mailbox_list(self) -> frozenset[str]:
        return allowlist.mailboxes(self.mailboxes)

    @property
    def stream_set(self) -> frozenset[str]:
        return allowlist.streams(self.streams)

    @model_validator(mode="after")
    def _clients(self) -> Settings:
        # A wrong list stops the service at start, not at the first push.
        clients = support.parse(self.support_instances, self.instance)
        listed = allowlist.mailboxes(self.mailboxes)
        allowlist.streams(self.streams)
        if listed and clients:
            # Support tickets go to clients' Minds from OpsWay's own deployment; one that lists
            # its people sends only theirs.
            raise ValueError("MAILBOXES and SUPPORT_INSTANCES can't both be set")
        return self

    @field_validator("orc_task_importance")
    @classmethod
    def _importance(cls, value: int) -> int:
        # Mind's importance runs 0-10.
        if not 0 <= value <= 10:
            raise ValueError("ORC_TASK_IMPORTANCE must be 0 to 10")
        return value

    @field_validator("mind_token")
    @classmethod
    def _bare_token(cls, value: str) -> str:
        # A secret made with `--data-file` keeps the file's trailing newline, and a header
        # can't carry one: httpx refuses to send it at all.
        return value.strip()
