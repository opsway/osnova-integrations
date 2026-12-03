"""Plain text from Jira's bodies, for the comment text the topic carries, and the
accounts a body mentions."""

from __future__ import annotations


def adf_text(node: object) -> str:
    """Flatten Atlassian Document Format to plain text.

    Jira stores bodies as a nested JSON document, not a string. Only the text
    leaves are wanted — panels, code blocks and tables all reduce to the words in
    them. A mention is a node with no text inside it, only its name (`@Sam
    Cho`) in its attributes, so it is read from there: without it
    "@Sam, can you estimate this?" reads "can you estimate this?", asked of no
    one.
    """
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(adf_text(x) for x in node)
    if isinstance(node, dict):
        parts = []
        if node.get("type") == "text" and "text" in node:
            parts.append(str(node["text"]))
        if node.get("type") == "mention":
            parts.append(_mention_name(node))
        if "content" in node:
            parts.append(adf_text(node["content"]))
        return " ".join(p for p in parts if p)
    return ""


def _mention_name(node: dict) -> str:
    """A mention's name as Jira shows it, `@` and all; nothing when it has none."""
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    name = str(attrs.get("text") or "").strip().lstrip("@").strip()
    return f"@{name}" if name else ""


def adf_mentions(node: object) -> dict[str, str]:
    """The accounts a body mentions: each account id once, in the order they first
    appear, with the name the mention shows (`""` when it shows none)."""
    out: dict[str, str] = {}

    def walk(n: object) -> None:
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            attrs = n.get("attrs") if isinstance(n.get("attrs"), dict) else {}
            account = str(attrs.get("id") or "").strip()
            if n.get("type") == "mention" and account and account not in out:
                out[account] = _mention_name(n).lstrip("@")
            walk(n.get("content"))

    walk(node)
    return out


def clean(*parts: str) -> str:
    """Join the pieces of one document and normalise whitespace."""
    return " ".join(" ".join(p for p in parts if p).split())
