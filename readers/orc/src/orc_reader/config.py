"""Settings, from the job's environment (deploy/40_deploy.sh sets them for orc-reader,
deploy/60_task_deploy.sh for orc-task-reader).

**`ORC_INSTANCE` is identity, not configuration.** It is in the uid of every organization this
reader names (`orc:<instance>:org:<uuid>`, the uid sync/orc minted), so it defaults to the host of
`ORC_BASE_URL`: the two disagreeing is a mistake with no symptom.
"""

from __future__ import annotations

from urllib.parse import urlparse

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- source ---
    # The ORC this job reads, scheme included. No default: the deploy sets it from its settings.
    orc_base_url: str
    # A personal access token of a platform admin: the AI usage report crosses every tenant, and
    # ORC gates it on `admin` on `platform:root` (orc.py says why nothing narrower reads it).
    orc_token: str = ""
    # Part of every uid. Empty means "the host of ORC_BASE_URL".
    orc_instance: str = ""
    # The OSNOVA instance ORC's platform record belongs to (osnova:<instance>:platform:<host>).
    # No default: the deploy sets it from its settings.
    osnova_instance: str

    # --- destination ---
    topic_project_id: str = ""
    ingested_topic: str = "orc-ingested"

    # --- the task job (orc-task-reader) ---
    # Where it stands in ORC's task events feed (cursor.py): one object in a bucket of the job's
    # own project. A bucket name is global, so it has no default: the deploy sets it from its
    # settings. Empty, only a dry run may go on, and it keeps its cursor in memory.
    task_state_bucket: str = ""
    task_state_object: str = "orc-task-reader/cursor.json"
    # Pages a run reads at most, and the events per page (ORC caps it at 500).
    task_pages: int = 10
    task_limit: int = 100

    # --- behaviour ---
    # Inert by default: a dry run reads ORC and reports what it would publish.
    dry_run: bool = True
    log_level: str = "INFO"

    @field_validator("orc_base_url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("http://", "https://")):
            raise ValueError("ORC_BASE_URL must include the scheme")
        return v

    @field_validator("task_pages")
    @classmethod
    def _pages(cls, v: int) -> int:
        if v < 1:
            raise ValueError("TASK_PAGES must be 1 or more")
        return v

    @field_validator("task_limit")
    @classmethod
    def _limit(cls, v: int) -> int:
        # ORC cuts a larger limit to its maximum, and a page is full when it holds `limit` rows:
        # above it, every full page would read as short and the rest would wait a minute.
        if not 1 <= v <= 500:
            raise ValueError("TASK_LIMIT must be 1 to 500 (ORC's maximum)")
        return v

    @property
    def task_dry_run_object(self) -> str:
        """A dry run's cursor: its own object, so a dry run never moves the live cursor, and
        flipping to publishing starts at `head` rather than where the dry runs got to."""
        stem, dot, ext = self.task_state_object.rpartition(".")
        return f"{stem}.dry-run.{ext}" if dot else f"{self.task_state_object}.dry-run"

    @field_validator("orc_token")
    @classmethod
    def _bare_token(cls, v: str) -> str:
        # A secret added with `--data-file` keeps the file's trailing newline.
        return v.strip()

    @model_validator(mode="after")
    def _instance(self) -> Settings:
        if not self.orc_instance.strip():
            host = urlparse(self.orc_base_url).hostname or ""
            if not host:
                raise ValueError(f"cannot derive ORC_INSTANCE from {self.orc_base_url!r}")
            object.__setattr__(self, "orc_instance", host)
        return self
