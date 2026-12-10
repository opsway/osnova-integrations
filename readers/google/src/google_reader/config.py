"""Environment-driven settings. No secrets — by design there are none."""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import participants

# Gmail scopes. Which one is requested is decided by the INCLUDE_BODIES flag
# below, and that flag is the single most consequential setting in this system.
#
# gmail.metadata  — headers and labels only. Bodies are not obtainable with the
#                   credential, so a code bug cannot leak them. Forbids the `q`
#                   parameter on messages.list.
# gmail.readonly  — full message content, including bodies and attachments.
#                   Permits `q`. Required for any analysis of what a message
#                   actually says (claims, commitments, requests).
#
# Switching from metadata to readonly is not a config tweak. It changes what the
# credential can reach, what the queue carries, what the graph stores, and what
# a compromise of this service yields. It also invalidates any statement that
# bodies are technically unreadable.
GMAIL_METADATA_SCOPE = "https://www.googleapis.com/auth/gmail.metadata"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

# Read-only Directory access, used only to enumerate which mailboxes exist
# and which OU each sits in.
DIRECTORY_SCOPE = "https://www.googleapis.com/auth/admin.directory.user.readonly"

# Calendar, read-only. Events and their attendees on each in-scope
# mailbox's primary calendar; nothing here can create, change or answer an
# invitation. `calendar.events.readonly` would be narrower for this lane's own
# token, but it would not narrow the credential: the delegation entry for
# mail-reader@ carries `calendar.readonly`, and DWD
# grants per entry, not per caller. So this lane asks for the scope the entry
# already lists, and needs no change in the Admin console.
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"


# MONITORED_MAILBOXES's value for every mailbox in the domain.
WHOLE_DOMAIN = "*"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    identity_project_id: str
    reader_sa_email: str

    topic_project_id: str
    ingested_topic: str = "message-ingested"

    gmail_push_topic: str

    # --- calendar ---------------------------------------------
    # Off unless set. Each in-scope mailbox's primary calendar is read with a
    # syncToken and its changes published to this topic, beside message-ingested.
    # Its subscriber is osnova-connector (Mind); the graph's calendar lane is
    # retired.
    calendar_enabled: bool = False
    calendar_topic: str = "calendar-ingested"
    # "Starting in N minutes": the lead, and how often the cron runs. A meeting
    # is reminded once, when its start is within lead + interval of a run.
    calendar_reminder_lead_minutes: int = 30
    calendar_cron_interval_minutes: int = 5
    # Description text is bounded like a body: an agenda, not a document.
    calendar_max_description_chars: int = 20_000

    workspace_domain: str
    directory_admin_email: str
    # --- allowlist: the primary scoping control -----------------------------
    # When non-empty, ONLY these addresses are ever read. Everything else in the
    # domain is out of scope, including accounts created later.
    #
    # This is the fail-closed direction, and it is why it is preferred over the
    # OU/exclusion model below. With a denylist, the default is "read everyone"
    # and a forgotten exclusion silently means a mailbox is read that should not
    # be. With an allowlist, a forgotten entry means one fewer mailbox is read —
    # the error is a gap in coverage, not a privacy breach.
    #
    # That asymmetry matters more since domain-wide delegation replaced the
    # per-OU Marketplace grant: Google no longer
    # withholds access for excluded OUs, so this application is the only thing
    # standing between the credential and every mailbox in the domain.
    #
    # `*` (alone) reads the whole domain: every account, those created later
    # included, unless an OU or a per-address exclusion below vetoes it It is
    # written out rather than left empty so that a list that empties by mistake
    # is never read as "everyone": the deploy refuses an empty value.
    #
    # Leave empty to fall back to OU-based scoping with exclusions.
    monitored_mailboxes: str = ""

    included_org_units: str = "/"
    excluded_org_units: str = ""
    # Individual mailboxes to never read, regardless of OU.
    #
    # Two reasons this exists rather than relying on OUs alone:
    #
    # 1. DIRECTORY_ADMIN_EMAIL must be inside the access grant, or the Directory
    #    read fails and nothing is discovered for anyone. That account therefore
    #    cannot be excluded at the Google layer — so it is excluded here
    #    instead.
    # 2. Honouring one person's opt-out should not require moving them between
    #    OUs and dragging their other inherited settings along.
    #
    # Weaker than an OU exclusion: this is enforced by our code, not by Google
    # withholding the grant. Use OU exclusion where you can, this where you
    # cannot.
    excluded_mailboxes: str = ""

    # Outside parties whose email is never published (participants.py): addresses or domains,
    # comma-separated. Unlike the vetoes above this is about whom our mailboxes write to, not
    # which mailboxes are read.
    excluded_email_participants: str = ""

    # --- the privacy-defining setting -----------------------------------
    # False: gmail.metadata, headers only, bodies not obtainable.
    # True:  gmail.readonly, full message text published to the graph queue.
    #
    # Anything that documents this system's privacy posture — the DPIA, the
    # staff notice, the scopes on the domain-wide delegation entry — must agree
    # with this value.
    include_bodies: bool = False

    # Bodies are truncated to this many characters before publishing. Entity and
    # claim extraction does not need a 5 MB thread dump, and Pub/Sub caps a
    # message at 10 MB, so an unbounded body is both wasteful and a hard failure
    # waiting to happen.
    max_body_chars: int = 100_000

    # Strip quoted reply history from bodies. Without this, every reply in a
    # thread re-carries the entire conversation: the graph stores the same text
    # N times and the enricher pays to re-read it N times.
    strip_quoted_replies: bool = True

    # --- thread context ---------------------------------------
    # Attach the prior messages of the thread to each record. Required for
    # claim extraction: "Yes, I confirm" carries no meaning without the
    # question it answers, and the graph holds no bodies to reconstruct it
    # from. Requires include_bodies — there is nothing to attach without it.
    #
    # This is the setting that makes the pipeline read mail from before
    # go-live: a reply arriving today pulls its parents whenever they were
    # sent. an earlier decision's "historical mail is never fetched" no longer holds as
    # written. Change the staff notice
    # with it.
    include_thread_context: bool = False

    # Total budget for the attached prior messages, in characters. Newest
    # first: the messages nearest the new one survive truncation, because
    # that is where the antecedent of "Yes, I confirm" almost always is.
    max_thread_context_chars: int = 400_000

    # Per-message cap inside the thread context. Lower than max_body_chars on
    # purpose — one pathological message must not consume the whole budget
    # and starve the twenty messages around it.
    max_thread_message_chars: int = 20_000

    # gzip the published payload above this size. Pub/Sub carries
    # bytes, so this costs no base64 padding. Below the threshold records stay
    # plain JSON and remain readable in the console.
    compress_above_bytes: int = 16_384

    # --- embeddings -------------------------------------------
    # Empty disables embedding entirely and records publish without vectors —
    # unsearchable, not broken. Points at the project that pays for Vertex.
    embed_project: str = ""
    embed_region: str = "europe-west1"
    embed_model: str = "text-multilingual-embedding-002"
    per_user_concurrency: int = 4
    mailbox_concurrency: int = 12
    reconcile_lookback_days: int = 14
    watch_renew_within_days: int = 3
    # How deep the very first load of a mailbox goes. A retention decision,
    # not a cost one — pick it with the DPIA, not by feel.
    # 0 means forward-only: historical mail is never listed or fetched at all.
    initial_backfill_days: int = 0
    # A mailbox with no push notification for this long is treated as stale,
    # which is the only detectable symptom of a silently lapsed watch.
    stale_after_hours: int = 36

    log_level: str = "INFO"

    # Set by Cloud Run. Used to validate the OIDC audience on push requests.
    service_url: str = Field(default="", alias="SERVICE_URL")

    @property
    def included_ous(self) -> list[str]:
        return [o.strip() for o in self.included_org_units.split(",") if o.strip()]

    @property
    def excluded_ous(self) -> list[str]:
        return [o.strip() for o in self.excluded_org_units.split(",") if o.strip()]

    @property
    def excluded_mailbox_set(self) -> set[str]:
        return {
            m.strip().lower() for m in self.excluded_mailboxes.split(",") if m.strip()
        }

    @property
    def excluded_participants(self) -> frozenset[str]:
        return participants.parse(self.excluded_email_participants)

    @property
    def monitored_mailbox_set(self) -> set[str]:
        return {
            m.strip().lower()
            for m in self.monitored_mailboxes.split(",")
            if m.strip() and m.strip() != WHOLE_DOMAIN
        }

    @property
    def whole_domain(self) -> bool:
        """True when MONITORED_MAILBOXES is `*`: every mailbox the vetoes allow."""
        return WHOLE_DOMAIN in {m.strip() for m in self.monitored_mailboxes.split(",")}

    @property
    def allowlist_mode(self) -> bool:
        """True when an explicit allowlist is in force."""
        return not self.whole_domain and bool(self.monitored_mailbox_set)

    @model_validator(mode="after")
    def _whole_domain_stands_alone(self) -> "Settings":
        # `*` beside addresses is ambiguous: someone meant a list, or meant
        # everyone and left the list behind. Refuse it rather than guess.
        if self.whole_domain and self.monitored_mailbox_set:
            raise ValueError(
                "MONITORED_MAILBOXES is either `*` (the whole domain) or a list "
                "of addresses, never both"
            )
        participants.parse(self.excluded_email_participants)
        return self

    @property
    def ingested_topic_path(self) -> str:
        return f"projects/{self.topic_project_id}/topics/{self.ingested_topic}"

    @property
    def calendar_topic_path(self) -> str:
        return f"projects/{self.topic_project_id}/topics/{self.calendar_topic}"

    @property
    def gmail_scope(self) -> str:
        """The Gmail scope this deployment requests. Derived, never set directly."""
        return GMAIL_READONLY_SCOPE if self.include_bodies else GMAIL_METADATA_SCOPE

    @property
    def message_format(self) -> str:
        """Gmail messages.get format. `metadata` cannot return a body at all."""
        return "full" if self.include_bodies else "metadata"

    @property
    def embedding_enabled(self) -> bool:
        """Embedding needs bodies; there is nothing to embed without them."""
        return bool(self.embed_project) and self.include_bodies

    @property
    def thread_context_enabled(self) -> bool:
        """Thread context needs bodies; without them there is nothing to attach."""
        return self.include_bodies and self.include_thread_context

    @property
    def supports_search_query(self) -> bool:
        """Whether messages.list accepts `q`.

        The metadata scope forbids it, which is why reconcile has an id-diff
        path. With readonly available, reconcile can bound the listing by date
        instead of fetching messages just to discover their dates.
        """
        return self.include_bodies

    def is_excluded(self, org_unit_path: str | None) -> bool:
        """True if a mailbox's OU is opted out.

        Matches the OU itself and anything beneath it, so a child OU added
        later under /Excluded is excluded without a code change.
        """
        if not org_unit_path:
            return False
        return any(
            org_unit_path == ex or org_unit_path.startswith(ex.rstrip("/") + "/")
            for ex in self.excluded_ous
        )

    def is_excluded_mailbox(self, email: str) -> bool:
        """True if this specific address is opted out, whatever its OU."""
        return email.strip().lower() in self.excluded_mailbox_set

    def is_monitored(self, email: str) -> bool:
        """True if the allowlist admits this address.

        Always True for the whole domain (`*`) or when no allowlist is
        configured, so the OU/exclusion model governs.
        """
        if not self.allowlist_mode:
            return True
        return email.strip().lower() in self.monitored_mailbox_set

    def is_out_of_scope(self, email: str, org_unit_path: str | None) -> bool:
        """The single scoping check every caller should use.

        Order matters: the allowlist gates entry, and exclusions then veto. An
        address appearing in both lists is excluded — a deny always beats an
        allow, so a mistaken allowlist entry cannot resurrect an opted-out
        mailbox.
        """
        if not self.is_monitored(email):
            return True
        return self.is_excluded_mailbox(email) or self.is_excluded(org_unit_path)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
