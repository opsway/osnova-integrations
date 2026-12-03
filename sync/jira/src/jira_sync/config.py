"""Environment-driven settings.

The Jira API token is a long-lived bearer credential that inherits every
permission of the account it belongs to — it is sent as HTTP Basic alongside the
account's email, which is Atlassian's scheme, not a choice available here. In
deployment it comes from Secret Manager; the env var below is for local runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlparse

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Dependency order, as in the Odoo sync: a project is read before the issues
# that reference it, so an issue never arrives pointing at a project the graph
# has not seen. `merge_edges` refuses an edge whose endpoints are missing, so
# reading out of order does not corrupt anything — it just silently drops edges,
# which is worse than an error because nothing reports it.
# Comments are not a separate read — they arrive with their issue — but they are
# listed so ENTITIES can turn them off, which halves the payload when only the
# issue spine is wanted.
READ_ORDER: tuple[str, ...] = ("project", "issue", "comment")


def _slug_for(url: str) -> str:
    """`https://example.atlassian.net` -> `example`.

    A Data Center host such as `jira.example.com` gives `jira`, which is a poor
    identity, so the first label is only taken when it is not the generic one.
    """
    host = urlparse(url).hostname or ""
    labels = [x for x in host.split(".") if x]
    if not labels:
        return ""
    return labels[1] if labels[0] == "jira" and len(labels) > 1 else labels[0]


@dataclass(frozen=True)
class Site:
    """One Atlassian tenant, and the uid namespace it owns.

    Exists because a second site is a second *namespace*, not a second job. One
    Atlassian API token is scoped to an **account**, not a tenant, so the same
    credential authenticates on every site the account belongs to — which means
    one job can read them all, and only one job should.

    Two jobs sharing the `jira` lane is not merely wasteful, it is wrong:
    `mirror_digest` is lane-wide, so each job would ask the graph what the lane
    holds, receive the *other* site's records, find them absent from its own
    source, and tombstone them. The reconciler's whole premise — ask the source
    what it has, ask the graph what it holds, send the difference — needs the two
    projections to cover the same ground. One writer per lane is what guarantees
    that.

    Deliberately exposes exactly `uid()` and `jira_site`, the only two things the
    record mappers ever needed from `Settings`, so a mapper takes a Site and is
    otherwise unchanged.
    """

    url: str
    jira_site: str

    def uid(self, kind: str, key: str) -> str:
        """`jira:{site}:{kind}:{KEY}` — the one place a uid is built for a site."""
        return f"jira:{self.jira_site}:{kind}:{key}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- instance ---
    # `https://example.atlassian.net`, or a Data Center host. Required: there is
    # no sane default, and guessing a tenant means sending an API token to a
    # host nobody chose.
    jira_url: str = ""
    # Additional sites, comma-separated, for reading more than one tenant in one
    # run: `https://example.atlassian.net,https://acme.atlassian.net`.
    #
    # One job, not one per site — see `Site`. The credential is the same because
    # an Atlassian API token belongs to an account rather than to a tenant, so
    # the only thing a second site needs is the account being a member of it.
    #
    # `JIRA_URL` still works and is the first site when both are set, so an
    # existing deployment keeps running unchanged.
    jira_urls: str = ""
    # Part of every uid this sync writes. Identity, not configuration: changing
    # it after an ingest forks every node. Derived from the host when unset,
    # because for `example.atlassian.net` the tenant name is already the slug.
    jira_site: str = ""

    # --- credentials ---
    # The account the token belongs to. Jira Cloud authenticates as
    # `Basic base64(email:token)`; the email is not optional decoration.
    jira_user: str = ""
    jira_api_key: str = ""

    # --- destination ---
    # The project holding the topic (example-topics, a GCP project id kept
    # after Mycelium itself was retired).
    topic_project_id: str = ""
    changed_topic: str = "jira-changed"
    dry_run: bool = True

    # --- state ---
    # What was last published, as one object in a bucket of this sync's own
    # project. Required to publish: without it every run would announce the
    # whole lane. A dry run without it diffs against an empty state.
    state_bucket: str = ""
    state_object: str = "jira-sync/state.json.gz"
    # The first run with no state remembers the lane as it stands and publishes
    # only the issues updated in this many minutes before it, which covers the
    # gap since the last run that diffed against the graph.
    baseline_lookback_minutes: int = 120

    # --- scope ---
    # Comma-separated project keys. Empty means every project the token can see,
    # which is the honest default: a sync that silently covers part of Jira
    # looks identical to one that covers all of it.
    projects: str = ""
    # A plain string for the same reason as the Odoo sync: pydantic-settings
    # JSON-decodes complex types at the dotenv source, before validators run.
    entities: str = ""
    batch_size: int = 100
    # Treat every source record as stale, skipping the diff, and publish it all.
    # For a deliberate replay. Not the default: it is every issue on the
    # topic, which Mind de-duplicates but still has to read.
    full: bool = False

    # Refresh exactly these uids and nothing else, comma-separated. Set per
    # execution (`gcloud run jobs execute --update-env-vars`), never on the job.
    resync_uids: str = ""

    log_level: str = "INFO"

    @model_validator(mode="after")
    def _derive_site(self) -> Settings:
        if not self.jira_site and self.jira_url:
            host = urlparse(self.jira_url).hostname or ""
            # `example.atlassian.net` -> example. A Data Center host such as
            # `jira.example.com` gives `jira`, which is a poor identity, so the
            # first label is only taken when it is not the generic one.
            labels = [x for x in host.split(".") if x]
            if labels:
                self.jira_site = labels[1] if labels[0] == "jira" and len(labels) > 1 else labels[0]
        return self

    @field_validator("jira_url")
    @classmethod
    def _url_has_a_scheme(cls, v: str) -> str:
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(f"jira_url must include the scheme (got {v!r})")
        return v.rstrip("/")

    @field_validator("jira_site")
    @classmethod
    def _site_is_a_slug(cls, v: str) -> str:
        if v and not re.fullmatch(r"[A-Za-z0-9_-]+", v):
            raise ValueError(
                f"jira_site must be a plain slug (got {v!r}) — it is part of every uid"
            )
        return v

    def require_credentials(self) -> None:
        """Fail before the first request, naming what is missing.

        A 401 from Jira and an unset variable are the same symptom and very
        different fixes, and the token is the one value that must never appear
        in the message that explains it.
        """
        missing = [
            name
            for name, value in (
                # Either satisfies the requirement: one site or several.
                ("JIRA_URL", self.jira_url or self.jira_urls),
                ("JIRA_USER", self.jira_user),
                ("JIRA_API_KEY", self.jira_api_key),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"missing {', '.join(missing)} — set them in sync/jira/.env or the "
                "deployed secret. JIRA_URL is the site, e.g. https://<tenant>.atlassian.net"
                " — JIRA_URLS takes several, comma-separated."
            )
        if not self.sites:
            # A URL was given and no slug could be derived from it. Separate from
            # the check above because the fix is different: the value is present
            # and unusable, rather than absent.
            raise ValueError(
                f"no site slug could be derived from {self.jira_url or self.jira_urls!r} "
                "— a site slug is part of every uid this sync writes, so it cannot be "
                "guessed. Set JIRA_SITE explicitly for a single site."
            )

    @property
    def sites(self) -> list[Site]:
        """Every tenant this run reads, in order, deduplicated by slug.

        `JIRA_URL` first when set, then `JIRA_URLS`. The order matters only for
        logs — projections from every site are combined before the diff, which is
        the property that makes one job safe where two are not.
        """
        urls = [u.strip().rstrip("/") for u in
                ([self.jira_url] + self.jira_urls.split(",")) if u and u.strip()]
        out: list[Site] = []
        seen: set[str] = set()
        for url in urls:
            slug = self.jira_site if (url == self.jira_url and self.jira_site) \
                else _slug_for(url)
            if not slug or slug in seen:
                continue
            seen.add(slug)
            out.append(Site(url=url, jira_site=slug))
        return out

    @property
    def site_slugs(self) -> set[str]:
        """The slugs read this run. What bounds deletion — see `reconcile.compare`."""
        return {s.jira_site for s in self.sites}

    @property
    def read_order(self) -> tuple[str, ...]:
        wanted = {e.strip() for e in self.entities.split(",") if e.strip()}
        if not wanted:
            return READ_ORDER
        return tuple(e for e in READ_ORDER if e in wanted)

    @property
    def project_keys(self) -> list[str]:
        return [p.strip().upper() for p in self.projects.split(",") if p.strip()]

    def uid(self, kind: str, key: str) -> str:
        """`jira:{site}:{kind}:{KEY}` — the one place a uid is built for this source.

        Keyed on the issue key rather than the numeric id because the key is what
        every human and every other system quotes, and because Jira's id is not
        stable across a site export/import while the key is. The cost is that
        moving an issue between projects changes its key, which Jira models as
        the same issue — the graph will see a deletion and a creation, and the
        relinker is the thing that proposes they are the same.
        """
        return f"jira:{self.jira_site}:{kind}:{key}"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
