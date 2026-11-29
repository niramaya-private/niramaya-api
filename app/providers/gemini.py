"""One small Gemini client shared by chat, OCR and embeddings, with a circuit breaker.

Every model call in the API goes through post(). The key travels in a header only and is never logged, request bodies are never logged.
Three failures in a row (5xx, 429, 402 or network) open the breaker for BREAKER_OPEN_S seconds: calls then fail fast with code OPEN
instead of waiting on a provider that is down. A success closes it. 400 class errors other than 402 and 429 do not count."""
import logging
import time

import httpx

from app.config import get_settings

log = logging.getLogger("niramaya.gemini")
BREAKER_FAILS = 3
BREAKER_OPEN_S = 30.0
_state: dict = {"fails": 0, "open_until": 0.0, "last_error": None}
_usage: dict = {"since": time.time(), "kinds": {}}  # tokens since this process started, by kind (chat, embeddings, web). The provider bills these.


class GeminiError(Exception):
    """code is one of OPEN, QUOTA, KEY_REJECTED, HTTP, NETWORK, BAD_RESPONSE."""

    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.code, self.status = code, status


def configured() -> bool:
    """True when a model key is set. The single check every feature uses."""
    return bool(get_settings().gemini_api_key)


def breaker_state() -> str:
    if time.monotonic() < _state["open_until"]:
        return "open"
    return "closed" if _state["fails"] < BREAKER_FAILS else "half-open"


def _record(ok: bool) -> None:
    if ok:
        _state.update(fails=0, last_error=None)
        return
    _state["fails"] += 1
    if _state["fails"] >= BREAKER_FAILS:
        _state["open_until"] = time.monotonic() + BREAKER_OPEN_S


def note_usage(kind: str, prompt: int, output: int) -> None:
    """Count one call. `output` is everything billed as output, thinking tokens included. Only numbers are kept, never text."""
    k = _usage["kinds"].setdefault(kind, {"calls": 0, "prompt_tokens": 0, "output_tokens": 0})
    k["calls"] += 1
    k["prompt_tokens"] += max(0, int(prompt or 0))
    k["output_tokens"] += max(0, int(output or 0))
    log.info("gemini usage kind=%s prompt=%s output=%s", kind, prompt, output)


def _count(path: str, data: dict) -> None:
    u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    p = u.get("prompt_tokens") or 0
    note_usage("embeddings" if path.startswith("/embeddings") else "chat", p, max(0, (u.get("total_tokens") or p) - p))  # total minus prompt includes the thinking tokens


def reset() -> None:
    _state.update(fails=0, open_until=0.0, last_error=None)


def retry_in_s() -> int | None:
    """Whole seconds until an open breaker lets calls through again, else None."""
    left = _state["open_until"] - time.monotonic()
    return max(1, round(left)) if left > 0 else None


def status() -> dict:
    """last_error is the code of the latest failure (never a message or body) until a call succeeds. OPEN fast-fails keep the real cause."""
    s = get_settings()
    return {"configured": configured(), "breaker": breaker_state(), "last_error": _state["last_error"], "retry_in_s": retry_in_s(), "base_url": s.gemini_base_url,
            "usage": {"since": int(_usage["since"]), "kinds": {k: dict(v) for k, v in _usage["kinds"].items()}},
            "models": {"chat": s.gemini_model, "ocr": s.gemini_ocr_model, "embeddings": s.gemini_embed_model}}


async def post(path: str, body: dict, timeout: float = 60) -> dict:
    """POST to Gemini and return the JSON object. Raises GeminiError, never anything from httpx."""
    s = get_settings()
    if breaker_state() == "open":
        raise GeminiError("OPEN")
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(s.gemini_base_url.rstrip("/") + path, json=body,
                             headers={"Authorization": f"Bearer {s.gemini_api_key}"})
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict) or data.get("error"):
            raise ValueError("error body")
        _count(path, data)
    except httpx.HTTPStatusError as exc:
        st = exc.response.status_code
        log.warning("gemini %s failed: HTTP %s", path, st)
        if st in (402, 429) or st >= 500:
            _record(False)
        code = "QUOTA" if st in (402, 429) else "KEY_REJECTED" if st in (401, 403) else "HTTP"
        _state["last_error"] = code
        raise GeminiError(code, st) from exc
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("gemini %s failed: %s", path, type(exc).__name__)
        _record(False)
        code = "NETWORK" if isinstance(exc, httpx.HTTPError) else "BAD_RESPONSE"
        _state["last_error"] = code
        raise GeminiError(code) from exc
    _record(True)
    return data
