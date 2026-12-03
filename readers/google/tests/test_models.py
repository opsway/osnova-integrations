"""The record contract: metadata only, and never a body."""

from __future__ import annotations

from google_reader.models import METADATA_HEADERS, MessageRecord

from .conftest import make_raw


def test_parses_parties_and_flags_internal_vs_external():
    raw = make_raw(
        "m1",
        sender="Alice Smith <Alice@Example.com>",
        to="bob@client.com, carol@example.com",
    )
    rec = MessageRecord.from_gmail(raw, mailbox="alice@example.com", domain="example.com")

    assert rec.sender is not None
    assert rec.sender.email == "alice@example.com", "address should be normalised to lowercase"
    assert rec.sender.name == "Alice Smith"
    assert rec.sender.internal is True

    by_email = {p.email: p for p in rec.to}
    assert by_email["bob@client.com"].internal is False
    assert by_email["carol@example.com"].internal is True


def test_uses_internal_date_not_the_date_header():
    """internalDate is Gmail's own clock. The Date: header is sender-controlled."""
    raw = make_raw("m1", days_ago=2)
    raw["payload"]["headers"].append({"name": "Date", "value": "Tue, 1 Jan 1990 00:00:00 +0000"})

    rec = MessageRecord.from_gmail(raw, mailbox="a@example.com", domain="example.com")

    assert rec.sent_at is not None
    assert rec.sent_at.year > 2000, "fell back to the forgeable Date header"


def test_permalink_references_instead_of_copying():
    raw = make_raw("m1")
    rec = MessageRecord.from_gmail(raw, mailbox="a@example.com", domain="example.com")

    assert rec.rfc822_message_id == "m1@mail.example.com"
    assert rec.permalink is not None
    assert "rfc822msgid" in rec.permalink


def test_body_is_absent_unless_explicitly_supplied():
    """Metadata-only mode must produce no content, structurally.

    The caller owns extraction and only passes a body when INCLUDE_BODIES is on.
    Building a record without one must never invent content from the payload.
    """
    raw = make_raw("m1")
    raw["payload"]["body"] = {"data": "c2hvdWxkIG5vdCBhcHBlYXI"}  # "should not appear"

    rec = MessageRecord.from_gmail(raw, mailbox="a@example.com", domain="example.com")

    assert rec.body_text is None
    assert rec.body_source is None
    assert rec.attachments == []


def test_body_is_carried_when_supplied():
    from google_reader.bodies import Attachment, ExtractedBody

    body = ExtractedBody(
        text="the actual message",
        source="text",
        truncated=True,
        quoted_stripped=True,
        attachments=[Attachment(filename="sow.pdf", mime_type="application/pdf", size=10)],
    )
    rec = MessageRecord.from_gmail(
        make_raw("m1"), mailbox="a@example.com", domain="example.com", body=body
    )

    assert rec.body_text == "the actual message"
    assert rec.body_truncated is True
    assert rec.body_quoted_stripped is True
    assert rec.attachments[0].filename == "sow.pdf"


def test_record_never_carries_attachment_content():
    """Attachment bytes are the boundary that did NOT move.

    Bodies are now in scope by decision. Attachment content is not: it needs a
    separate messages.attachments.get call that this system never makes. If a
    content field appears here, that decision was made by accident.
    """
    forbidden = {"payload", "raw", "parts", "attachment_data", "attachment_content"}
    assert not (forbidden & set(MessageRecord.model_fields))

    from google_reader.models import AttachmentRef

    assert set(AttachmentRef.model_fields) == {"filename", "mime_type", "size"}, (
        "AttachmentRef gained a field — if it carries content, attachment bytes "
        "are now leaving Gmail and that is a separate privacy decision"
    )


def test_metadata_header_allowlist_has_no_content_headers():
    assert "Subject" in METADATA_HEADERS
    for h in METADATA_HEADERS:
        assert h.lower() not in {"content-type", "content-disposition"}


def test_threading_headers_are_parsed_for_graph_edges():
    raw = make_raw("m2")
    raw["payload"]["headers"] += [
        {"name": "References", "value": "<a@x.com> <b@x.com>"},
        {"name": "In-Reply-To", "value": "<b@x.com>"},
    ]

    rec = MessageRecord.from_gmail(raw, mailbox="a@example.com", domain="example.com")

    assert rec.references == ["a@x.com", "b@x.com"]
    assert rec.in_reply_to == "b@x.com"


def test_missing_headers_do_not_raise():
    """Real mailboxes contain drafts and malformed mail with almost no headers."""
    raw = {"id": "m3", "threadId": "t", "payload": {}}
    rec = MessageRecord.from_gmail(raw, mailbox="a@example.com", domain="example.com")

    assert rec.gmail_id == "m3"
    assert rec.sender is None
    assert rec.permalink is None
    assert rec.to == []
