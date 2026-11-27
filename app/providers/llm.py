"""The language model behind the agent harness. OpenRouter first. Direct Gemini is only a last resort when its optional key is set. Else an offline fake.

chat(messages, tools, system, web) takes OpenAI style messages and returns an LLMResult. The fake never writes text:
provider == "fake" tells the harness to run the deterministic planner instead. Keys travel in headers only and are never logged.
Quota (429), timeouts and network failures raise LLMUnavailable with a stable code so the caller can fall back cleanly."""
import json
import logging
import uuid
from dataclasses import dataclass, field

import httpx

from app.config import get_settings
from app.providers import openrouter

log = logging.getLogger("niramaya.llm")
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class LLMUnavailable(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class LLMResult:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)  # [{id, name, args}]
    provider: str = "fake"
    sources: list[dict] = field(default_factory=list)  # web results: [{url, title}]


def provider_name() -> str:
    s = get_settings()
    p = (s.llm_provider or "auto").lower()
    if p == "fake":
        return "fake"
    if p == "openrouter":
        return "openrouter" if s.openrouter_api_key else "fake"
    if p == "gemini":
        return "gemini" if s.gemini_api_key else "fake"
    return "openrouter" if s.openrouter_api_key else ("gemini" if s.gemini_api_key else "fake")


def _or_fail(exc: Exception) -> LLMUnavailable:
    code = getattr(exc, "code", "")
    if code == "QUOTA":
        return LLMUnavailable("LLM_QUOTA", "The language model is over its quota right now.")
    if code == "KEY_REJECTED":
        return LLMUnavailable("LLM_KEY_REJECTED", "The language model key was rejected.")
    if code in ("HTTP", "OPEN", "BAD_RESPONSE"):
        return LLMUnavailable("LLM_UNAVAILABLE", "The language model could not answer.")
    return LLMUnavailable("LLM_UNAVAILABLE", "The language model could not be reached.")


def _fail(exc: Exception, who: str) -> LLMUnavailable:
    if isinstance(exc, httpx.HTTPStatusError):
        st = exc.response.status_code
        log.warning("%s call failed: HTTP %s", who, st)
        if st == 429 or st == 402:
            return LLMUnavailable("LLM_QUOTA", "The language model is over its quota right now.")
        if st in (401, 403):
            return LLMUnavailable("LLM_KEY_REJECTED", "The language model key was rejected.")
        return LLMUnavailable("LLM_UNAVAILABLE", "The language model could not answer.")
    log.warning("%s call failed: %s", who, type(exc).__name__)
    return LLMUnavailable("LLM_UNAVAILABLE", "The language model could not be reached.")


async def chat(messages: list[dict], tools: list[dict] | None = None, system: str | None = None, web: bool = False) -> LLMResult:
    """tools: [{name, description, parameters}] (JSON schema). Raises LLMUnavailable when a configured provider fails."""
    prov = provider_name()
    if prov == "openrouter":
        try:
            return await _openrouter(messages, tools, system, web)
        except LLMUnavailable:
            if get_settings().gemini_api_key and not get_settings().llm_provider.lower() == "openrouter":
                log.warning("openrouter failed, trying optional direct gemini")
                return await _gemini(messages, tools, system, web)
            raise
    if prov == "gemini":
        return await _gemini(messages, tools, system, web)
    return LLMResult(provider="fake")


async def _openrouter(messages, tools, system, web) -> LLMResult:
    s = get_settings()
    body: dict = {"model": s.openrouter_model, "temperature": 0,
                  "messages": ([{"role": "system", "content": system}] if system else []) + messages}
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]
    if web:
        body["plugins"] = [{"id": "web", "max_results": 4}]
    try:
        msg = (await openrouter.post("/chat/completions", body))["choices"][0]["message"]
    except (openrouter.OpenRouterError, KeyError, IndexError, TypeError) as exc:
        raise _or_fail(exc) from exc
    calls = []
    for tc in msg.get("tool_calls") or []:
        try:
            args = json.loads(tc["function"].get("arguments") or "{}")
        except ValueError:
            args = {}
        calls.append({"id": tc.get("id") or uuid.uuid4().hex[:8], "name": tc["function"]["name"], "args": args if isinstance(args, dict) else {}})
    srcs = [{"url": a["url_citation"]["url"], "title": a["url_citation"].get("title") or a["url_citation"]["url"]}
            for a in msg.get("annotations") or [] if a.get("type") == "url_citation" and a.get("url_citation", {}).get("url")]
    return LLMResult((msg.get("content") or "").strip(), calls, "openrouter", srcs)


def _to_gemini(messages: list[dict]) -> list[dict]:
    out, names = [], {}
    for m in messages:
        if m["role"] == "assistant":
            parts = [{"text": m["content"]}] if m.get("content") else []
            for tc in m.get("tool_calls") or []:
                names[tc["id"]] = tc["name"]
                parts.append({"functionCall": {"name": tc["name"], "args": tc["args"]}})
            out.append({"role": "model", "parts": parts or [{"text": ""}]})
        elif m["role"] == "tool":
            out.append({"role": "user", "parts": [{"functionResponse": {"name": names.get(m["tool_call_id"], "tool"), "response": {"result": m["content"]}}}]})
        else:
            out.append({"role": "user", "parts": [{"text": m["content"]}]})
    return out


def _clean_schema(sch):
    """Gemini accepts a subset of JSON schema: drop titles, defaults and anyOf wrappers."""
    if isinstance(sch, dict):
        if "anyOf" in sch:
            non_null = [x for x in sch["anyOf"] if x.get("type") != "null"]
            return _clean_schema(non_null[0]) if non_null else {"type": "string"}
        return {k: ({n: _clean_schema(x) for n, x in v.items()} if k == "properties" else _clean_schema(v)) for k, v in sch.items() if k not in ("title", "default", "additionalProperties", "$defs", "maxLength", "minLength", "maxItems", "minItems", "minimum", "maximum")}
    if isinstance(sch, list):
        return [_clean_schema(x) for x in sch]
    return sch


async def _gemini(messages, tools, system, web) -> LLMResult:
    s = get_settings()
    body: dict = {"contents": _to_gemini(messages), "generationConfig": {"temperature": 0}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if web:  # Google Search grounding cannot be mixed with function declarations, so the web call carries no tools
        body["tools"] = [{"google_search": {}}]
    elif tools:
        body["tools"] = [{"functionDeclarations": [{"name": t["name"], "description": t["description"], "parameters": _clean_schema(t["parameters"])} for t in tools]}]
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(GEMINI.format(model=s.gemini_model), headers={"x-goog-api-key": s.gemini_api_key}, json=body)
        r.raise_for_status()
        cand = r.json()["candidates"][0]
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        raise _fail(exc, "gemini") from exc
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts).strip()
    calls = [{"id": uuid.uuid4().hex[:8], "name": p["functionCall"]["name"], "args": p["functionCall"].get("args") or {}} for p in parts if "functionCall" in p]
    srcs = [{"url": g["web"]["uri"], "title": g["web"].get("title") or g["web"]["uri"]} for g in (cand.get("groundingMetadata") or {}).get("groundingChunks") or [] if g.get("web", {}).get("uri")]
    return LLMResult(text, calls, "gemini", srcs)
