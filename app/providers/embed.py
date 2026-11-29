"""Text embeddings, 256 dimensions. Gemini (GEMINI_EMBED_MODEL, `dimensions` 256) when GEMINI_API_KEY is set, else an offline hashing embedding.
The fake is a bag of hashed words and word pairs, so it matches on shared vocabulary, not on meaning."""
import hashlib
import logging
import math
import re

from app.config import get_settings
from app.providers import gemini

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


def status() -> dict:
    return {"provider": "gemini" if gemini.configured() else "offline-hash", "model": get_settings().gemini_embed_model, "dim": DIM}


def _fit(v: list[float]) -> list[float]:
    """Unit length, DIM wide. A longer vector is truncated (valid for Matryoshka trained models), a shorter one is an error."""
    if len(v) < DIM:
        raise ValueError("short vector")
    v = v[:DIM]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


BATCH = 100  # Google accepts at most 100 inputs per embeddings request


async def embed(texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    for i in range(0, len(texts), BATCH):
        out += await _embed_batch(texts[i:i + BATCH])
    return out


async def _embed_batch(texts: list[str]) -> list[list[float]]:
    if not gemini.configured():
        return [fake_embed(t) for t in texts]
    try:
        res = await gemini.post("/embeddings", {"model": get_settings().gemini_embed_model, "input": texts,
                                                    "dimensions": DIM, "encoding_format": "float"}, timeout=45)
        rows = sorted(res["data"], key=lambda e: e.get("index", 0)) if all("index" in e for e in res["data"]) else list(res["data"])  # Google omits index, order is input order
        if len(rows) != len(texts):
            raise ValueError("count mismatch")
        return [_fit(e["embedding"]) for e in rows]
    except (gemini.GeminiError, KeyError, TypeError, ValueError) as exc:
        log.warning("embedding failed: %s", type(exc).__name__)
        raise EmbedError("Embeddings are unavailable.") from exc
