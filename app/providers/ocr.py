"""Lab report extraction. Offline fake (text files only) by default, Gemini when GEMINI_API_KEY is set."""
import base64
import json
import logging
import re
from dataclasses import dataclass

import httpx

from app.config import get_settings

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
    key = get_settings().gemini_api_key
    if not key:
        return [], "No OCR provider is configured, so this file was stored but not read."
    return await _gemini(data, mime, key), None


_SCHEMA = {"type": "OBJECT", "properties": {"results": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "analyte": {"type": "STRING"}, "value": {"type": "NUMBER"}, "unit": {"type": "STRING"},
    "ref_low": {"type": "NUMBER"}, "ref_high": {"type": "NUMBER"}}, "required": ["analyte", "value"]}}},
    "required": ["results"]}


async def _gemini(data: bytes, mime: str, key: str) -> list[LabDraft]:
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    body = {
        "contents": [{"parts": [
            {"text": "Extract every laboratory result from this report. Return only values that are printed in the "
                     "document. Do not guess missing values or reference ranges; omit them instead."},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": _SCHEMA, "temperature": 0},
    }
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(url, headers={"x-goog-api-key": key}, json=body)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        items = json.loads(text)["results"]
        return [LabDraft(i["analyte"], float(i["value"]), i.get("unit"), i.get("ref_low"), i.get("ref_high"))
                for i in items if i.get("analyte") and i.get("value") is not None]
    except (httpx.HTTPError, KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
        log.warning("gemini extraction failed: %s", type(exc).__name__)
        raise ExtractionError("The OCR provider could not read this document.") from exc
