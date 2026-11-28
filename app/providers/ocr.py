"""Lab report extraction. Offline fake (text files only) by default, OpenRouter (OPENROUTER_OCR_MODEL) when OPENROUTER_API_KEY is set."""
import base64
import json
import logging
import re
from dataclasses import dataclass

from app.config import get_settings
from app.providers import openrouter

log = logging.getLogger("niramaya.ocr")


@dataclass
class LabDraft:
    analyte: str
    value: float
    unit: str | None
    ref_low: float | None
    ref_high: float | None


class ExtractionError(Exception):
    pass


_LINE = re.compile(
    r"^\s*(?P<name>[A-Za-z][A-Za-z0-9 ()/%.\-]{1,60}?)\s*[:\-]?\s+(?P<value>-?\d+(?:\.\d+)?)\s*"
    r"(?P<unit>[A-Za-z%/µ.^0-9]{0,14})\s*"
    r"(?:\(\s*(?P<lo>-?\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(?P<hi>-?\d+(?:\.\d+)?)\s*\))?\s*$")


def parse_text(text: str) -> list[LabDraft]:
    out = []
    for line in text.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        out.append(LabDraft(m["name"].strip(), float(m["value"]), (m["unit"] or None),
                            float(m["lo"]) if m["lo"] else None, float(m["hi"]) if m["hi"] else None))
    return out


async def extract_labs(data: bytes, mime: str) -> tuple[list[LabDraft], str | None]:
    """Return (drafts, note). Raises ExtractionError when a configured provider fails."""
    if mime == "text/plain":
        return parse_text(data.decode("utf-8", errors="replace")), None
    if not openrouter.configured():
        return [], "No OCR provider is configured, so this file was stored but not read."
    return await _openrouter(data, mime), None


_SCHEMA = {"type": "object", "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
    "analyte": {"type": "string"}, "value": {"type": "number"}, "unit": {"type": ["string", "null"]},
    "ref_low": {"type": ["number", "null"]}, "ref_high": {"type": ["number", "null"]}},
    "required": ["analyte", "value", "unit", "ref_low", "ref_high"], "additionalProperties": False}}},
    "required": ["results"], "additionalProperties": False}
_PROMPT = ("Extract every laboratory result from this report. Return only values that are printed in the "
           "document. Do not guess missing values or reference ranges; use null instead.")


def _file_part(data: bytes, mime: str) -> dict:
    url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    if mime == "application/pdf":
        return {"type": "file", "file": {"filename": "report.pdf", "file_data": url}}
    return {"type": "image_url", "image_url": {"url": url}}


async def _openrouter(data: bytes, mime: str) -> list[LabDraft]:
    body = {"model": get_settings().openrouter_ocr_model, "temperature": 0, "max_tokens": get_settings().llm_max_tokens,
            "messages": [{"role": "user", "content": [{"type": "text", "text": _PROMPT}, _file_part(data, mime)]}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "lab_results", "strict": True, "schema": _SCHEMA}}}
    try:
        res = await openrouter.post("/chat/completions", body, timeout=90)
        items = json.loads(res["choices"][0]["message"]["content"])["results"]
        return [LabDraft(i["analyte"], float(i["value"]), i.get("unit"), i.get("ref_low"), i.get("ref_high"))
                for i in items if i.get("analyte") and i.get("value") is not None]
    except (openrouter.OpenRouterError, KeyError, IndexError, TypeError, ValueError) as exc:
        log.warning("ocr extraction failed: %s", type(exc).__name__)
        raise ExtractionError("The OCR provider could not read this document.") from exc
