"""Extract readable text from a Gmail message payload.

Only reachable when INCLUDE_BODIES is on (gmail.readonly). With the metadata
scope, Gmail returns no body data at all and none of this runs.

Three jobs, each of which is easy to get quietly wrong:

1. **Walk the MIME tree.** A real message is a nested multipart structure.
   text/plain and text/html sit at unpredictable depths, and attachment parts
   carry an attachmentId instead of inline data.

2. **Strip quoted reply history.** This matters more than it looks. Without it,
   every reply re-carries the whole conversation: a 10-message thread stores its
   first message 10 times, and the enricher pays to re-read it 10 times. It also
   wrecks claim extraction — a promise quoted back three times looks like three
   promises.

3. **Bound the size.** Pub/Sub rejects messages over 10 MB, and no amount of
   thread dump improves entity extraction. Truncation is explicit and recorded,
   never silent.

Quote stripping is best-effort by nature — there is no standard for reply
markers. The patterns here are deliberately conservative: better to leave some
quoted text in than to truncate a genuine message at the word "From:".
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

# --- quoted-reply markers ---------------------------------------------------
# Everything from the first match onward is treated as quoted history.
# Conservative on purpose: each of these is a strong signal on its own line.
_QUOTE_CUTS = [
    # "On Tue, 4 Aug 2026 at 09:12, Alice <a@x.com> wrote:"
    re.compile(r"^\s*On .{10,200}\bwrote:\s*$", re.MULTILINE),
    # Outlook / older clients
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*Forwarded message\s*-{2,}\s*$", re.MULTILINE | re.IGNORECASE),
    # A long separator line immediately followed by a From: header block
    re.compile(r"^\s*[_-]{10,}\s*\n\s*From:\s", re.MULTILINE),
    # Apple Mail
    re.compile(r"^\s*Begin forwarded message:\s*$", re.MULTILINE),
]

# HTML containers that hold quoted history.
_HTML_QUOTE_CUTS = [
    re.compile(r'<div[^>]*class="[^"]*gmail_quote[^"]*"', re.IGNORECASE),
    re.compile(r'<div[^>]*id="(?:divRplyFwdMsg|appendonsend)"', re.IGNORECASE),
    re.compile(r"<blockquote", re.IGNORECASE),
    re.compile(r'<hr[^>]*id="stopSpelling"', re.IGNORECASE),
]

_WS = re.compile(r"[ \t]+")
_BLANKS = re.compile(r"\n{3,}")


@dataclass
class Attachment:
    """Attachment metadata only. Content is never fetched or decoded."""

    filename: str
    mime_type: str
    size: int | None = None


@dataclass
class ExtractedBody:
    text: str | None = None
    # "text" when taken from text/plain, "html" when derived from text/html.
    source: str | None = None
    truncated: bool = False
    quoted_stripped: bool = False
    attachments: list[Attachment] = field(default_factory=list)


class _TextExtractor(HTMLParser):
    """Minimal HTML-to-text. Not a renderer — just readable text for the graph."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "head"):
            self._skip_depth += 1
        elif tag in ("p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head") and self._skip_depth:
            self._skip_depth -= 1
        elif tag in ("p", "div", "tr", "li"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        return "".join(self._chunks)


def decode_part(data: str | None) -> str:
    """Decode Gmail's base64url part data.

    Gmail omits padding, and bodies routinely contain bytes that are not valid
    UTF-8 in whatever charset the sender claimed — so decoding replaces rather
    than raising. A mangled character is acceptable; losing the message is not.
    """
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        return ""
    return raw.decode("utf-8", errors="replace")


def walk(payload: dict) -> tuple[str, str, list[Attachment]]:
    """Depth-first walk of the MIME tree.

    Returns (text_plain, text_html, attachments). Prefers the first part of each
    type found, which for multipart/alternative is the sender's own ordering.
    """
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[Attachment] = []

    def visit(part: dict) -> None:
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        filename = part.get("filename") or ""

        # An attachmentId means the content lives elsewhere and must be fetched
        # separately. We never do that — filename and type only.
        if filename or body.get("attachmentId"):
            if filename:
                attachments.append(
                    Attachment(
                        filename=filename,
                        mime_type=mime or "application/octet-stream",
                        size=body.get("size"),
                    )
                )
            return

        if mime == "text/plain":
            plain_parts.append(decode_part(body.get("data")))
        elif mime == "text/html":
            html_parts.append(decode_part(body.get("data")))

        for child in part.get("parts") or []:
            visit(child)

    visit(payload or {})
    return (
        "\n".join(p for p in plain_parts if p),
        "\n".join(h for h in html_parts if h),
        attachments,
    )


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001
        # Malformed HTML is common in real mail; fall back to a blunt tag strip
        # rather than dropping the message.
        return re.sub(r"<[^>]+>", " ", html)
    return parser.text()


def cut_html_quotes(html: str) -> tuple[str, bool]:
    """Truncate HTML at the first quoted-history container."""
    earliest = len(html)
    for pattern in _HTML_QUOTE_CUTS:
        m = pattern.search(html)
        if m and m.start() < earliest:
            earliest = m.start()
    if earliest < len(html):
        return html[:earliest], True
    return html, False


def strip_quoted(text: str) -> tuple[str, bool]:
    """Remove quoted reply history from plain text."""
    stripped = False

    earliest = len(text)
    for pattern in _QUOTE_CUTS:
        m = pattern.search(text)
        if m and m.start() < earliest:
            earliest = m.start()
    if earliest < len(text):
        text = text[:earliest]
        stripped = True

    # Drop residual '>' quote lines that appear before any cut marker.
    lines = text.split("\n")
    kept = [ln for ln in lines if not ln.lstrip().startswith(">")]
    if len(kept) != len(lines):
        stripped = True
        text = "\n".join(kept)

    return text, stripped


def normalise(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS.sub(" ", text)
    text = _BLANKS.sub("\n\n", text)
    return text.strip()


def extract(
    payload: dict,
    *,
    max_chars: int,
    strip_quotes: bool = True,
) -> ExtractedBody:
    """Turn a Gmail payload into bounded, readable text."""
    plain, html, attachments = walk(payload)

    quoted_stripped = False
    source: str | None = None
    text = ""

    if plain.strip():
        source = "text"
        text = plain
        if strip_quotes:
            text, quoted_stripped = strip_quoted(text)
    elif html.strip():
        source = "html"
        if strip_quotes:
            html, quoted_stripped = cut_html_quotes(html)
        text = html_to_text(html)
        if strip_quotes:
            text, also = strip_quoted(text)
            quoted_stripped = quoted_stripped or also

    text = normalise(text)

    truncated = False
    if len(text) > max_chars:
        # Cut on a whitespace boundary so the tail is not a broken word.
        cut = text.rfind(" ", 0, max_chars)
        text = text[: cut if cut > max_chars // 2 else max_chars]
        truncated = True

    return ExtractedBody(
        text=text or None,
        source=source if text else None,
        truncated=truncated,
        quoted_stripped=quoted_stripped,
        attachments=attachments,
    )
