"""Web search through Gemini's Google Search grounding.

Google's OpenAI compatible endpoint (used for everything else) rejects the search tool, so this one call uses the native generateContent
endpoint. Checked against the live API on 2026-11-29: `tools: [{"google_search": {}}]` returns text plus groundingMetadata
(groundingChunks with web.uri and web.title, webSearchQueries). The uri is a Google redirect, the title is the site's domain.
Shares the circuit breaker of app/providers/gemini.py. The key travels in a header only and nothing is logged beyond the status."""
import logging

import httpx

from app.config import get_settings
from app.providers import gemini

log = logging.getLogger("niramaya.gemini")


async def search(question: str, system: str, timeout: float = 45) -> tuple[str, list[dict]]:
    """Returns (text, [{url, title}]). Raises gemini.GeminiError, never anything from httpx."""
    s = get_settings()
    if gemini.breaker_state() == "open":
        raise gemini.GeminiError("OPEN")
    base = s.gemini_base_url.rstrip("/").removesuffix("/openai")
    body = {"contents": [{"role": "user", "parts": [{"text": question}]}], "systemInstruction": {"parts": [{"text": system}]},
            "tools": [{"google_search": {}}], "generationConfig": {"temperature": 0, "maxOutputTokens": s.llm_max_tokens}}
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{base}/models/{s.gemini_model}:generateContent", json=body, headers={"x-goog-api-key": s.gemini_api_key})
        r.raise_for_status()
        cand = r.json()["candidates"][0]
        text = "".join(p.get("text", "") for p in cand["content"]["parts"]).strip()
        chunks = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
        um = r.json().get("usageMetadata") or {}
        gemini.note_usage("web", um.get("promptTokenCount", 0), (um.get("candidatesTokenCount") or 0) + (um.get("thoughtsTokenCount") or 0))
    except httpx.HTTPStatusError as exc:
        st = exc.response.status_code
        log.warning("gemini web search failed: HTTP %s", st)
        if st in (402, 429) or st >= 500:
            gemini._record(False)
        raise gemini.GeminiError("QUOTA" if st in (402, 429) else "KEY_REJECTED" if st in (401, 403) else "HTTP", st) from exc
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        log.warning("gemini web search failed: %s", type(exc).__name__)
        gemini._record(False)
        raise gemini.GeminiError("NETWORK" if isinstance(exc, httpx.HTTPError) else "BAD_RESPONSE") from exc
    gemini._record(True)
    return text, [{"url": w["uri"], "title": w.get("title") or w["uri"]} for ch in chunks if (w := ch.get("web")) and w.get("uri")]
