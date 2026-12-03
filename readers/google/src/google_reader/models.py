"""The normalized record that leaves this system.

This is the complete set of fields the context graph ever receives.

**Message body text is included when INCLUDE_BODIES is on.** That is a
deliberate decision, taken to allow claim and commitment extraction, and it is
the single biggest determinant of this system's privacy posture. When the flag
is off, `body_text` is always None and the credential cannot obtain one.

Attachment *content* is never included in either mode — only filenames, MIME
types and sizes. Reading attachment content would require a separate fetch that
this system does not perform.

Keep this model narrow. It is the contract the DPIA describes, so widening it
is a privacy decision, not a refactor.
"""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import getaddresses
from urllib.parse import quote

from pydantic import BaseModel, Field

from .bodies import ExtractedBody

# The only headers requested from Gmail. Anything not on this list is never
# fetched, which is cheaper and keeps the blast radius honest.
METADATA_HEADERS = [
    "From",
    "To",
    "Cc",
    "Reply-To",
    "Subject",
    "Date",
    "Message-ID",
    "References",
    "In-Reply-To",
]


class Party(BaseModel):
    email: str
    name: str | None = None
    internal: bool = False


class AttachmentRef(BaseModel):
    """Attachment metadata. Never its content."""

    filename: str
    mime_type: str
    size: int | None = None


class ThreadMessage(BaseModel):
    """One earlier message of the thread, carried as context.

    Deliberately narrower than MessageRecord: this is what the analyst needs to
    *read* the conversation, not a second citable record. Labels, attachments
    and per-mailbox state are absent because nothing consumes them here — the
    citation target is always the record's own `gmail_id`.
    """

    rfc822_message_id: str | None = None
    sent_at: datetime | None = None
    sender: Party | None = None
    subject: str | None = None
    body_text: str | None = None
    body_truncated: bool = False


class MessageRecord(BaseModel):
    """One Gmail message, as the graph sees it."""

    # identity. Two keys, two jobs —
    #   rfc822_message_id  is the same email everywhere it appears (may be None
    #                      when the sender omits the header)
    #   (mailbox, gmail_id) is *this* copy, and (mailbox, thread_id) is the only
    #                      way back to the thread at the source: a Gmail thread
    #                      opens in the context of a mailbox that holds it.
    # gmail_id and thread_id are BOTH per-mailbox. The same email has a
    # different gmail_id and a different thread_id in every recipient's copy.
    gmail_id: str
    thread_id: str
    rfc822_message_id: str | None = None

    # the mailbox this was observed in; the same message appears in several
    mailbox: str

    # graph edges
    sender: Party | None = None
    to: list[Party] = Field(default_factory=list)
    cc: list[Party] = Field(default_factory=list)
    reply_to: list[Party] = Field(default_factory=list)

    # threading
    references: list[str] = Field(default_factory=list)
    in_reply_to: str | None = None

    # context
    subject: str | None = None
    sent_at: datetime | None = None
    label_ids: list[str] = Field(default_factory=list)
    # The same labels by name, in label_ids' order. A user label's id
    # is per mailbox and means nothing downstream; its name is what the owner
    # chose, e.g. "Private" or "Private/Health", which a consumer honours.
    label_names: list[str] = Field(default_factory=list)
    size_estimate: int | None = None

    # The stable thread identity, and the only one that survives crossing
    # mailboxes: derived from the References/In-Reply-To chain, which is a
    # header and therefore byte-identical in every recipient's copy. thread_id
    # cannot do this job — Gmail assigns a different one per mailbox.
    thread_key: str | None = None

    # content — populated only when INCLUDE_BODIES is on
    body_text: str | None = None
    # "text" if taken from text/plain, "html" if derived from text/html
    body_source: str | None = None
    body_truncated: bool = False
    # True if quoted reply history was removed. Downstream should know it is
    # seeing only the new content of a reply, not the whole thread.
    body_quoted_stripped: bool = False
    # Filenames and types only. Content is never fetched.
    attachments: list[AttachmentRef] = Field(default_factory=list)

    # The messages that came before this one in the thread, oldest first.
    # Populated only when INCLUDE_THREAD_CONTEXT is on. This is the processing
    # context; `body_text` above stays the citation target, which is why they
    # are separate fields and not one concatenated blob.
    thread_context: list[ThreadMessage] = Field(default_factory=list)
    # True when the context hit the character budget and older messages were
    # dropped. The analyst is seeing a window, not the thread.
    thread_context_truncated: bool = False

    # --- vector. Numbers, not text: a vector does not read back into
    # prose, which is what lets search live in the graph while §2.2's "no bodies
    # in the graph" still holds. It cannot show you the mail — that is what
    # source_mailbox, source_thread_id and permalink are for.
    #
    # One vector per message, over subject + body_text. A second thread-wide
    # vector existed briefly and was removed: search reaches a terse reply
    # through its thread rather than by matching it directly.
    #
    # vec_model travels with it so a mismatch is detectable at query time
    # instead of silently returning nonsense.
    vec: list[float] = Field(default_factory=list)
    vec_text_hash: str | None = None
    vec_truncated: bool = False
    vec_model: str | None = None
    vec_dims: int | None = None

    # reference, not copy
    permalink: str | None = None

    # provenance
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    schema_version: int = 1

    @staticmethod
    def _parties(raw: str | None, domain: str) -> list[Party]:
        if not raw:
            return []
        out: list[Party] = []
        for name, addr in getaddresses([raw]):
            if not addr or "@" not in addr:
                continue
            addr = addr.strip().lower()
            out.append(
                Party(
                    email=addr,
                    name=(name or None),
                    internal=addr.endswith("@" + domain.lower()),
                )
            )
        return out

    @staticmethod
    def _sent_at(raw: dict) -> datetime | None:
        """internalDate is epoch millis and is the reliable ordering key.

        The Date: header is sender-controlled and often wrong, so it is never
        used for ordering — including for the thread-context sort, where a
        wrong order would put a reply before the message it answers.
        """
        internal_date = raw.get("internalDate")
        if not internal_date:
            return None
        try:
            return datetime.fromtimestamp(int(internal_date) / 1000, tz=UTC)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _permalink(rfc822_id: str | None) -> str | None:
        if not rfc822_id:
            return None
        # rfc822msgid: search resolves for any mailbox that holds the message,
        # so the link works for whoever opens it and we store no content.
        return (
            "https://mail.google.com/mail/u/0/#all/"
            + quote(f"rfc822msgid:{rfc822_id}", safe="")
        )

    @staticmethod
    def _thread_key(
        references: list[str], in_reply_to: str | None, own_id: str | None
    ) -> str | None:
        """The root of the reply chain, or this message if it starts one.

        `references` lists the chain oldest-first, so its head is the thread
        root. Falling back to `in_reply_to` covers clients that send only that,
        and to the message's own id for a thread's first message.

        Imperfect on purpose: a client that rewrites References can split one
        conversation into two thread_keys. Accepted — the failure is a thread
        analysed in two halves, not a wrong attribution, and the alternative
        (union-find across every shared reference id) is a lot of machinery for
        a rare client bug.
        """
        return (references[0] if references else None) or in_reply_to or own_id

    @classmethod
    def from_gmail(
        cls,
        raw: dict,
        mailbox: str,
        domain: str,
        body: ExtractedBody | None = None,
        thread_context: list[ThreadMessage] | None = None,
        thread_context_truncated: bool = False,
        label_names: list[str] | None = None,
    ) -> MessageRecord:
        """Build a record from a messages.get response.

        `body` is passed only when INCLUDE_BODIES is on; the caller owns the
        extraction so this model stays a pure mapping. When it is None the
        record carries no content, which is the metadata-only contract.
        """
        payload = raw.get("payload") or {}
        headers = {
            (h.get("name") or "").lower(): (h.get("value") or "")
            for h in payload.get("headers") or []
        }

        rfc822 = (headers.get("message-id") or "").strip().strip("<>") or None

        sent_at = cls._sent_at(raw)

        senders = cls._parties(headers.get("from"), domain)

        references = [
            r.strip().strip("<>")
            for r in (headers.get("references") or "").split()
            if r.strip()
        ]
        in_reply_to = (headers.get("in-reply-to") or "").strip().strip("<>") or None

        return cls(
            gmail_id=raw["id"],
            thread_id=raw.get("threadId", ""),
            rfc822_message_id=rfc822,
            mailbox=mailbox.lower(),
            sender=senders[0] if senders else None,
            to=cls._parties(headers.get("to"), domain),
            cc=cls._parties(headers.get("cc"), domain),
            reply_to=cls._parties(headers.get("reply-to"), domain),
            references=references,
            in_reply_to=in_reply_to,
            thread_key=cls._thread_key(references, in_reply_to, rfc822),
            subject=headers.get("subject") or None,
            sent_at=sent_at,
            label_ids=raw.get("labelIds") or [],
            label_names=label_names or [],
            size_estimate=raw.get("sizeEstimate"),
            permalink=cls._permalink(rfc822),
            body_text=body.text if body else None,
            body_source=body.source if body else None,
            body_truncated=body.truncated if body else False,
            body_quoted_stripped=body.quoted_stripped if body else False,
            attachments=[
                AttachmentRef(
                    filename=a.filename, mime_type=a.mime_type, size=a.size
                )
                for a in (body.attachments if body else [])
            ],
            thread_context=thread_context or [],
            thread_context_truncated=thread_context_truncated,
        )


# --- calendar -----------------------------------------------------
#
# One record per *change* to a meeting, not per event copy: the same meeting is
# on every attendee's calendar, and the reader publishes a change once, keyed by
# the meeting's iCalUID (plus the occurrence's original start for one changed
# occurrence of a series). Keep this as narrow as MessageRecord: it is the
# contract the DPIA describes for calendar content.

CALENDAR_KINDS = (
    "created",
    "moved",
    "cancelled",
    "attendees",
    "description",
    "starting_soon",
    # Since the graph subscribes too, the
    # reader publishes every fact change and each consumer drops the kinds it
    # has no use for. osnova-connector ignores these four, as before.
    "retitled",
    "responses",
    "organizer",
    "baseline",
    # A meeting announced before is now private (or confidential). Carries its
    # keys and nothing else; subscribers stop mirroring it, Mind never sees it.
    "withdrawn",
)


class EventTime(BaseModel):
    """Google's own shape: a dateTime with its zone, or a date for all-day events."""

    date_time: str | None = None
    date: str | None = None
    time_zone: str | None = None


class CalendarAttendee(BaseModel):
    email: str
    name: str | None = None
    # needsAction | accepted | declined | tentative
    response: str | None = None
    optional: bool = False
    organizer: bool = False
    internal: bool = False


class CalendarRecord(BaseModel):
    """One change to one meeting, as the queue carries it."""

    kind: str
    # With `kind` and `key_hash`, what makes this change unique: the new start
    # for a move, a digest of the attendee list or the description, the start
    # for a reminder. A consumer builds its idempotency key from the three.
    version: str

    # identity. `key` is the meeting: its iCalUID, or
    # "<iCalUID>@<original start>" for one occurrence of a series that was
    # changed on its own. `series_hash` is the iCalUID's alone, so every
    # occurrence of a stand-up meets the series.
    key: str
    key_hash: str
    ical_uid: str
    series_hash: str
    recurring: bool = False
    # The series' RRULE/EXDATE lines, for a series; empty for one occurrence.
    recurrence: list[str] = Field(default_factory=list)
    original_start: EventTime | None = None
    # For one occurrence changed on its own: the Google id of its series
    # (`recurringEventId`). Its own `event_id` is `<series>_<original start>`.
    recurring_event_id: str | None = None

    # where it was read: per mailbox, like gmail_id
    mailbox: str
    event_id: str
    html_link: str | None = None

    status: str = "confirmed"
    title: str | None = None
    start: EventTime | None = None
    end: EventTime | None = None
    all_day: bool = False
    # For a move: where it was before.
    previous_start: EventTime | None = None
    previous_end: EventTime | None = None

    organizer: CalendarAttendee | None = None
    attendees: list[CalendarAttendee] = Field(default_factory=list)
    attendees_added: list[str] = Field(default_factory=list)
    attendees_removed: list[str] = Field(default_factory=list)
    # Rooms are resources on the attendee list; carried by name, not as people.
    rooms: list[str] = Field(default_factory=list)

    location: str | None = None
    conference_link: str | None = None
    # The agenda, as text (Calendar stores HTML). Bounded.
    description: str | None = None
    description_truncated: bool = False

    visibility: str | None = None
    event_type: str | None = None
    updated: datetime | None = None
    # The meeting (a one-off, or one occurrence) had already ended when this
    # change was read. Published for the graph, which mirrors what happened;
    # a consumer that only looks ahead (osnova-connector) drops it. A series is
    # never past.
    past: bool = False

    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    schema_version: int = 1
