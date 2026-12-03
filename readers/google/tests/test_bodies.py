"""Body extraction: MIME walking, quote stripping, bounding."""

from __future__ import annotations

import base64

from google_reader import bodies


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def part(mime: str, text: str, **extra) -> dict:
    return {"mimeType": mime, "body": {"data": b64(text), **extra.pop("body", {})}, **extra}


# -- decoding --------------------------------------------------------------


def test_decodes_unpadded_base64url():
    """Gmail omits padding. Naive b64decode raises on that."""
    raw = "hello world, this needs padding"
    assert bodies.decode_part(b64(raw)) == raw


def test_undecodable_data_returns_empty_not_raises():
    assert bodies.decode_part("!!!not base64!!!") == ""
    assert bodies.decode_part(None) == ""


def test_invalid_utf8_is_replaced_not_fatal():
    """Real mail carries bytes that don't match the charset it claims."""
    data = base64.urlsafe_b64encode(b"caf\xff\xfe bar").decode().rstrip("=")
    out = bodies.decode_part(data)
    assert "bar" in out, "a bad byte lost the whole message"


# -- MIME walking ----------------------------------------------------------


def test_prefers_text_plain_over_html():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [part("text/plain", "the plain one"), part("text/html", "<p>the html one</p>")],
    }
    result = bodies.extract(payload, max_chars=10_000)
    assert result.text == "the plain one"
    assert result.source == "text"


def test_falls_back_to_html_when_no_plain_part():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [part("text/html", "<p>Hello <b>there</b></p>")],
    }
    result = bodies.extract(payload, max_chars=10_000)
    assert result.source == "html"
    assert "Hello" in result.text and "there" in result.text
    assert "<b>" not in result.text


def test_walks_deeply_nested_parts():
    """text/plain routinely sits three levels down in real mail."""
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {
                "mimeType": "multipart/related",
                "parts": [
                    {
                        "mimeType": "multipart/alternative",
                        "parts": [part("text/plain", "buried treasure")],
                    }
                ],
            }
        ],
    }
    result = bodies.extract(payload, max_chars=10_000)
    assert result.text == "buried treasure"


def test_attachment_metadata_captured_but_never_content():
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            part("text/plain", "see attached"),
            {
                "mimeType": "application/pdf",
                "filename": "contract.pdf",
                "body": {"attachmentId": "abc123", "size": 91234},
            },
        ],
    }
    result = bodies.extract(payload, max_chars=10_000)

    assert result.text == "see attached"
    assert len(result.attachments) == 1
    a = result.attachments[0]
    assert a.filename == "contract.pdf"
    assert a.mime_type == "application/pdf"
    assert a.size == 91234
    # There is no field for content, and no fetch is performed.
    assert not hasattr(a, "content")


def test_attachment_part_body_is_not_treated_as_message_text():
    """A part with a filename must never be read as the message body."""
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            part("text/plain", "real body"),
            part("text/plain", "ATTACHED FILE CONTENTS", filename="notes.txt"),
        ],
    }
    result = bodies.extract(payload, max_chars=10_000)
    assert "ATTACHED FILE CONTENTS" not in (result.text or "")


# -- quote stripping -------------------------------------------------------


def test_strips_on_wrote_marker():
    """The big one: without this, a 10-message thread stores msg 1 ten times."""
    text = (
        "Yes, Friday works for me.\n\n"
        "On Tue, 4 Aug 2026 at 09:12, Alice <alice@x.com> wrote:\n"
        "> Can we meet Friday?\n"
        "> Also the invoice is attached.\n"
    )
    payload = {"mimeType": "text/plain", "body": {"data": b64(text)}}
    result = bodies.extract(payload, max_chars=10_000)

    assert "Yes, Friday works for me." in result.text
    assert "Can we meet Friday?" not in result.text
    assert result.quoted_stripped is True


def test_strips_outlook_original_message():
    text = "Approved.\n\n-----Original Message-----\nFrom: bob@x.com\nSubject: Please approve\n"
    payload = {"mimeType": "text/plain", "body": {"data": b64(text)}}
    result = bodies.extract(payload, max_chars=10_000)
    assert result.text.strip() == "Approved."
    assert result.quoted_stripped is True


def test_strips_bare_angle_quoted_lines():
    text = "New content here.\n> old line one\n> old line two\nmore new content"
    payload = {"mimeType": "text/plain", "body": {"data": b64(text)}}
    result = bodies.extract(payload, max_chars=10_000)
    assert "old line" not in result.text
    assert "New content here." in result.text
    assert "more new content" in result.text


def test_strips_gmail_quote_div_in_html():
    html = (
        "<p>Sounds good.</p>"
        '<div class="gmail_quote"><blockquote>Original question here</blockquote></div>'
    )
    payload = {"mimeType": "text/html", "body": {"data": b64(html)}}
    result = bodies.extract(payload, max_chars=10_000)
    assert "Sounds good." in result.text
    assert "Original question" not in result.text


def test_quote_stripping_can_be_disabled():
    text = "Reply.\n\nOn Tue, 4 Aug 2026 at 09:12, Alice <a@x.com> wrote:\n> original\n"
    payload = {"mimeType": "text/plain", "body": {"data": b64(text)}}
    result = bodies.extract(payload, max_chars=10_000, strip_quotes=False)
    assert "original" in result.text
    assert result.quoted_stripped is False


def test_conservative_no_false_cut_on_the_word_from():
    """'From:' mid-message must not truncate a genuine body."""
    text = (
        "Here's the summary you asked for.\n"
        "From: our side, the numbers look fine.\n"
        "Let me know if you want detail."
    )
    payload = {"mimeType": "text/plain", "body": {"data": b64(text)}}
    result = bodies.extract(payload, max_chars=10_000)
    assert "Let me know if you want detail." in result.text, (
        "quote stripping was too aggressive and truncated real content"
    )


# -- bounding --------------------------------------------------------------


def test_truncates_at_limit_and_flags_it():
    payload = {"mimeType": "text/plain", "body": {"data": b64("word " * 5000)}}
    result = bodies.extract(payload, max_chars=200)
    assert len(result.text) <= 200
    assert result.truncated is True


def test_truncation_does_not_split_a_word():
    payload = {"mimeType": "text/plain", "body": {"data": b64("alpha bravo charlie delta echo")}}
    result = bodies.extract(payload, max_chars=17)
    assert not result.text.endswith("cha")
    assert result.truncated is True


def test_short_body_is_not_flagged_truncated():
    payload = {"mimeType": "text/plain", "body": {"data": b64("brief")}}
    result = bodies.extract(payload, max_chars=10_000)
    assert result.truncated is False


# -- degenerate input ------------------------------------------------------


def test_empty_payload_yields_no_body():
    result = bodies.extract({}, max_chars=10_000)
    assert result.text is None
    assert result.source is None
    assert result.attachments == []


def test_malformed_html_still_yields_text():
    payload = {"mimeType": "text/html", "body": {"data": b64("<p>unclosed <b>bold")}}
    result = bodies.extract(payload, max_chars=10_000)
    assert "unclosed" in result.text


def test_script_and_style_content_excluded():
    html = "<style>.a{color:red}</style><script>alert(1)</script><p>visible</p>"
    payload = {"mimeType": "text/html", "body": {"data": b64(html)}}
    result = bodies.extract(payload, max_chars=10_000)
    assert "visible" in result.text
    assert "color:red" not in result.text
    assert "alert" not in result.text
