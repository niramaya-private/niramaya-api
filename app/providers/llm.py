"""The language model behind the agent harness. Gemini (Gemini 2.5 Flash by default). Else an offline fake.

chat(messages, tools, system, web) takes OpenAI style messages and returns an LLMResult. The fake never writes text:
provider == "fake" tells the harness to run the deterministic planner instead. Keys travel in headers only and are never logged.
Quota (429), timeouts and network failures raise LLMUnavailable with a stable code so the caller can fall back cleanly."""
import json
import logging
import uuid
from dataclasses import dataclass, field

from app.config import get_settings
from app.providers import gemini, gemini_web

log = logging.getLogger("niramaya.llm")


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
    if p == "gemini":
        return "gemini" if s.gemini_api_key else "fake"
    return "gemini" if s.gemini_api_key else "fake"


def _or_fail(exc: Exception) -> LLMUnavailable:
    code = getattr(exc, "code", "")
    if code == "QUOTA":
        return LLMUnavailable("LLM_QUOTA", "The language model is over its quota right now.")
    if code == "KEY_REJECTED":
        return LLMUnavailable("LLM_KEY_REJECTED", "The language model key was rejected.")
    if code in ("HTTP", "OPEN", "BAD_RESPONSE"):
        return LLMUnavailable("LLM_UNAVAILABLE", "The language model could not answer.")
    return LLMUnavailable("LLM_UNAVAILABLE", "The language model could not be reached.")


async def chat(messages: list[dict], tools: list[dict] | None = None, system: str | None = None, web: bool = False, max_tokens: int | None = None) -> LLMResult:
    """tools: [{name, description, parameters}] (JSON schema). Raises LLMUnavailable when a configured provider fails."""
    prov = provider_name()
    if prov == "gemini" and web:  # Google Search grounding is only offered on the native endpoint
        try:
            text, srcs = await gemini_web.search(next((m["content"] for m in reversed(messages) if m["role"] == "user"), ""), system or "")
        except gemini.GeminiError as exc:
            raise _or_fail(exc) from exc
        return LLMResult(text, [], "gemini", srcs)
    if prov == "gemini":
        return await _gemini(messages, tools, system, web, max_tokens)
    return LLMResult(provider="fake")


def _wire(messages: list[dict]) -> list[dict]:
    """Assistant turns carry our own tool call shape {id, name, args}; the chat API wants {id, type, function: {name, arguments}}."""
    out = []
    for m in messages:
        calls = m.get("tool_calls")
        if calls and "function" not in calls[0]:
            m = {**m, "tool_calls": [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c.get("args") or {})}} for c in calls]}
        out.append(m)
    return out


async def _gemini(messages, tools, system, web, max_tokens=None) -> LLMResult:
    s = get_settings()
    body: dict = {"model": s.gemini_model, "temperature": 0, "max_tokens": max_tokens or s.llm_max_tokens, "reasoning_effort": s.llm_reasoning_effort,
                  "messages": ([{"role": "system", "content": system}] if system else []) + _wire(messages)}
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]
    try:
        msg = (await gemini.post("/chat/completions", body))["choices"][0]["message"]
    except (gemini.GeminiError, KeyError, IndexError, TypeError) as exc:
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
    return LLMResult((msg.get("content") or "").strip(), calls, "gemini", srcs)
