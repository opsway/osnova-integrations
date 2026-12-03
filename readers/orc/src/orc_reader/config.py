"""Settings, from the job's environment (deploy/40_deploy.sh sets them).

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
