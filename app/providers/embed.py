"""Text embeddings, 256 dimensions. Gemini when GEMINI_API_KEY is set, else an offline hashing embedding.
The fake is a bag of hashed words and word pairs, so it matches on shared vocabulary, not on meaning."""
import hashlib
import logging
import math
import re

import httpx

from app.config import get_settings

log = logging.getLogger("niramaya.embed")
DIM = 256
_WORD = re.compile(r"[\w]+", re.UNICODE)


class EmbedError(Exception):
    pass


def tokens(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text)]


def fake_embed(text: str) -> list[float]:
    ws = tokens(text)
    grams = ws + [f"{a}_{b}" for a, b in zip(ws, ws[1:])]
    v = [0.0] * DIM
    for g in grams:
        h = int(hashlib.md5(g.encode()).hexdigest(), 16)
        v[h % DIM] += 1.0 if (h >> 8) & 1 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


async def embed(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    key = get_settings().gemini_api_key
    if not key:
        return [fake_embed(t) for t in texts]
    try:
        async with httpx.AsyncClient(timeout=45) as c:
            r = await c.post("https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:batchEmbedContents",
                             headers={"x-goog-api-key": key}, json={"requests": [
                                 {"model": "models/gemini-embedding-001", "content": {"parts": [{"text": t}]}, "outputDimensionality": DIM}
                                 for t in texts]})
        r.raise_for_status()
        out = []
        for e in r.json()["embeddings"]:
            v = e["values"]
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        log.warning("embedding failed: %s", type(exc).__name__)
        raise EmbedError("Embeddings are unavailable.") from exc
