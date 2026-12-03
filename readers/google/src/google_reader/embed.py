"""Vertex text embeddings, computed in the reader as records are published.

Same shape as `sync/jira/src/jira_sync/embed.py` and the Odoo one —
for why Vertex rather than a model we host, for truncate-and-flag rather
than LLM summarisation, for storing only the indexed width. This is the
third copy of that logic; a shared module is the obvious next step and is
deliberately not taken here, because doing it would mean changing two live lanes
to land a third.

**Why the reader and not a consumer**. Briefly: the Pub/Sub content
store is scaffolding with a scheduled sunset, and once it is deleted this
process is the only place a message body ever exists. Embedding here is the end
state, not a shortcut.

**One document per message**: subject + the message's own new text. A second,
thread-wide vector was built, measured in production and removed — has
the numbers. The short version is that a terse reply does not need to be
findable by search on its own: search finds the substantive message in the
thread, and the graph's thread_key edges reach the reply from there. A second
vector pays Vertex to replace a traversal.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time

import httpx
import structlog

log = structlog.get_logger(__name__)

# Pinned with its version, deliberately. Google's own docs say an unversioned
# name is "merely a legacy pointer to another model and isn't stable" — it moves
# under you, and nothing errors when it does: the new vectors simply stop
# matching the old ones.
MODEL = os.environ.get("EMBED_MODEL", "text-multilingual-embedding-002")
REGION = os.environ.get("EMBED_REGION", "europe-west1")
# The project that pays for Vertex.
PROJECT = os.environ.get("EMBED_PROJECT", "")

# Two limits apply per request and only one is about instance count: the API
# takes up to 250 instances *and* at most 20,000 tokens, so a fixed batch size
# is wrong. 16,000 against the real 20,000 — the headroom is not timidity, since
# tokens are estimated from characters and Ukrainian, Polish and code-heavy text
# tokenise worse than the ratio assumes.
MAX_INSTANCES = int(os.environ.get("EMBED_MAX_INSTANCES", "200"))
TOKEN_BUDGET = int(os.environ.get("EMBED_TOKEN_BUDGET", "16000"))
CHARS_PER_TOKEN = 3

# 384 measured on the Jira corpus rather than taken from a model card. Reused
# here so one vector index serves every source — a mail vector and an issue
# vector have to be comparable to answer "what else is about this".
INDEX_DIMS = int(os.environ.get("EMBED_INDEX_DIMS", "384"))

# 2,048 tokens, in characters because we cannot tokenise the way the model does
# without shipping its tokeniser. 3 chars/token is pessimistic on purpose.
MAX_CHARS = int(os.environ.get("EMBED_MAX_CHARS", str(2048 * 3)))

RETRIES = int(os.environ.get("EMBED_RETRIES", "5"))
BACKOFF = float(os.environ.get("EMBED_BACKOFF", "2"))


class EmbedError(RuntimeError):
    """Vertex refused in a way retrying will not fix."""


def est_tokens(text: str) -> int:
    """A deliberately high guess at how many tokens a string costs."""
    return max(1, len(text) // CHARS_PER_TOKEN + 1)


def batches(texts: list[str]) -> list[list[str]]:
    """Group texts into requests satisfying both of the API's limits.

    A single text can never exceed the budget alone because `fit` has already
    capped it, so a group is never empty and no text is silently dropped.
    """
    out: list[list[str]] = []
    current: list[str] = []
    tokens = 0
    for t in texts:
        cost = est_tokens(t)
        if current and (tokens + cost > TOKEN_BUDGET or len(current) >= MAX_INSTANCES):
            out.append(current)
            current, tokens = [], 0
        current.append(t)
        tokens += cost
    if current:
        out.append(current)
    return out


def text_hash(text: str) -> str:
    """A hash of exactly the text that gets embedded.

    Of the *truncated* text, not the original: two records differing only past
    the cut produce the same vector, so they must produce the same hash or a
    re-embed would never converge.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def fit(text: str) -> tuple[str, bool]:
    """Trim to the model's input limit, keeping the START of the text.

    An earlier version kept the *end*, which was right while a thread-wide
    document existed — a conversation's current state is in its last message.
    With only the per-message document left it is a bug: the subject is
    prepended, so trimming from the front drops the single most topical field in
    the record. `MAX_BODY_CHARS` allows 100,000, so any body over ~6,100
    characters lost its subject entirely and nothing reported it.

    Same direction as the Jira lane now, which is one fewer departure to
    justify.
    """
    clean = " ".join((text or "").split())
    if len(clean) <= MAX_CHARS:
        return clean, False
    return clean[:MAX_CHARS], True


def truncate(vector: list[float], dims: int = INDEX_DIMS) -> list[float]:
    """A Matryoshka slice, re-normalised.

    Re-normalising is not optional: cosine similarity over an unnormalised slice
    compares vectors of different lengths and the shorter always loses, which is
    a wrong ranking that still looks like a plausible one.
    """
    v = vector[:dims]
    norm = sum(x * x for x in v) ** 0.5
    return [x / norm for x in v] if norm else v


def message_document(subject: str | None, body: str | None) -> str:
    """The document that gets embedded: subject plus this message's own text.

    Deliberately not the thread. `thread_context` still travels on the record
    for the analyst to read — it is just not embedded.
    """
    return " ".join(p for p in (subject or "", body or "") if p).strip()


class Embedder:
    """Vertex, or nothing. Disabled without a project, and says so once."""

    def __init__(self, project: str = "", region: str = "", model: str = "") -> None:
        self.project = project or PROJECT
        self.region = region or REGION
        self.model = model or MODEL
        self.enabled = bool(self.project)
        self._client = httpx.AsyncClient(timeout=120.0)
        self._token = ""
        self._token_at = 0.0
        if not self.enabled:
            log.warning("EMBED_PROJECT unset — records publish without vectors")

    async def close(self) -> None:
        await self._client.aclose()

    async def _bearer(self) -> str:
        """The service's own identity from the metadata server.

        Cached for fifty minutes: tokens last an hour, and minting one per
        request adds a round trip to every batch for no benefit.
        """
        if self._token and time.time() - self._token_at < 3000:
            return self._token
        r = await self._client.get(
            "http://metadata.google.internal/computeMetadata/v1/instance/"
            "service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
            timeout=10.0,
        )
        r.raise_for_status()
        self._token = r.json()["access_token"]
        self._token_at = time.time()
        return self._token

    @property
    def url(self) -> str:
        return (
            f"https://{self.region}-aiplatform.googleapis.com/v1/projects/"
            f"{self.project}/locations/{self.region}/publishers/google/"
            f"models/{self.model}:predict"
        )

    async def _post(self, texts: list[str]) -> list[list[float]]:
        body = {
            # RETRIEVAL_DOCUMENT, not the default. The model embeds a stored
            # document differently from a search query, and using one task type
            # for both is a measurable loss that no error reports.
            "instances": [
                {"content": t, "task_type": "RETRIEVAL_DOCUMENT"} for t in texts
            ],
        }
        last: Exception | None = None
        for attempt in range(RETRIES):
            try:
                r = await self._client.post(
                    self.url,
                    json=body,
                    headers={"Authorization": f"Bearer {await self._bearer()}"},
                )
                if r.status_code == 429 or r.status_code >= 500:
                    raise EmbedError(f"{r.status_code} from Vertex")
                if r.status_code >= 400:
                    # A 400 is our request being wrong — usually input over the
                    # token limit. Retrying sends the same wrong request again.
                    raise EmbedError(f"{r.status_code}: {r.text[:200]}") from None
                preds = r.json().get("predictions") or []
                return [p["embeddings"]["values"] for p in preds]
            except EmbedError as exc:
                msg = str(exc)
                if "429" not in msg and not msg.startswith("5"):
                    raise
                last = exc
            except httpx.HTTPError as exc:
                last = exc
            if attempt < RETRIES - 1:
                # asyncio.sleep, not time.sleep: this runs on the same loop as
                # the Gmail push handler and every other mailbox sync, so a
                # blocking backoff here would stall all of them. The Jira copy
                # uses time.sleep correctly — it is a synchronous job.
                await asyncio.sleep(BACKOFF * (2**attempt))
        raise EmbedError(f"gave up after {RETRIES} attempts: {last}")

    async def encode(self, texts: list[str]) -> list[list[float]]:
        """Vectors for every text, in order. Packed against the token budget."""
        if not self.enabled or not texts:
            return [[] for _ in texts]
        out: list[list[float]] = []
        for batch in batches(texts):
            out.extend(await self._post(batch))
        return out
