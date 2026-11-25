"""Turns a consult transcript into a structured draft. Rules by default, Gemini when a key is set.
Whatever produces the draft, the result is checked against the drug catalog and stays a draft until a doctor confirms."""
import json
import logging
import re

from app.careplan.analytes import canon, find_tests

import httpx

from app.config import get_settings
from app.drugs.catalog import scan_text

log = logging.getLogger("niramaya.extract")

SYMPTOMS = {
    "fever": ["fever", "temperature", "बुखार", "ज्वर", "പനി", "காய்ச்சல்"],
    "cough": ["cough", "खांसी", "खाँसी", "ചുമ", "இருமல்"],
    "headache": ["headache", "head ache", "सिर दर्द", "सिरदर्द", "തലവേദന", "தலைவலி"],
    "chest pain": ["chest pain", "सीने में दर्द", "നെഞ്ചുവേദന", "நெஞ்சு வலி"],
    "breathlessness": ["breathless", "shortness of breath", "सांस फूल", "ശ്വാസംമുട്ട"],
    "vomiting": ["vomit", "उल्टी", "ഛർദ്ദി"],
    "nausea": ["nausea", "मिचली", "ഓക്കാനം"],
    "dizziness": ["dizz", "चक्कर", "തലകറക്കം"],
    "fatigue": ["tired", "fatigue", "weakness", "कमज़ोरी", "थकान", "ക്ഷീണം"],
    "abdominal pain": ["stomach pain", "abdominal pain", "पेट दर्द", "വയറുവേദന"],
    "sore throat": ["sore throat", "गले में दर्द", "തൊണ്ടവേദന"],
    "body ache": ["body ache", "body pain", "बदन दर्द", "ശരീരവേദന"],
    "frequent urination": ["frequent urination", "passing urine often", "बार बार पेशाब"],
    "swelling": ["swelling", "सूजन", "വീക്കം"],
}
DIAG = [re.compile(p, re.I) for p in (
    r"diagnos(?:is|ed)(?: is| with| as|:)?\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and | with )",
    r"suffering from\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and )",
    r"this (?:looks like|is|seems like)\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and )",
    r"likely\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and )",
    r"निदान[:\s]+([^\.\n,;]{3,60})",
)]
DOSE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|mcg|g|ml|iu|units?)\b", re.I)
DURATION = re.compile(r"(?:for|x)\s*(\d+)\s*(day|days|week|weeks|month|months)\b|(\d+)\s*(day|days|week|weeks|month|months)\b", re.I)
FOLLOW = re.compile(r"(?:review|follow[- ]?up|come back|see me)[^.]{0,30}?(?:after|in)\s+(\d+)\s*(day|days|week|weeks)", re.I)
STOP = re.compile(r"\b(stop|discontinue|do not take|no need of|avoid taking)\b", re.I)
ADVICE = re.compile(r"\b(advise|advice|avoid|drink|rest|diet|exercise|walk|follow[- ]?up|review|come back|reduce|monitor|check)\b", re.I)
FREQ = [
    (re.compile(r"\b(thrice|three times|3 times|3x|tds|tid|1-1-1|three times a day)\b", re.I), ["08:00", "14:00", "20:00"]),
    (re.compile(r"\b(twice|two times|2 times|2x|bd|bid|1-0-1|twice a day|morning and (?:night|evening))\b", re.I), ["08:00", "20:00"]),
    (re.compile(r"\b(four times|4 times|4x|qid|qds)\b", re.I), ["07:00", "12:00", "17:00", "22:00"]),
    (re.compile(r"\b(at night|bedtime|hs|0-0-1|night)\b", re.I), ["21:00"]),
    (re.compile(r"\b(once|od|1-0-0|once a day|daily|every morning|morning)\b", re.I), ["08:00"]),
]
FOOD = [(re.compile(r"after (?:food|meals?)", re.I), "after_food"), (re.compile(r"before (?:food|meals?)", re.I), "before_food"),
        (re.compile(r"(?:with|during) (?:food|meals?)", re.I), "with_food"), (re.compile(r"empty stomach", re.I), "empty_stomach")]


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?।])\s+|\n+", text) if s.strip()]


def _days(n: int, unit: str) -> int:
    return n * (30 if unit.lower().startswith("month") else 7 if unit.lower().startswith("week") else 1)


TEST_WORD = re.compile(r"\b(test|tests|scan|x-?ray|ultrasound|ecg|ekg|blood work|investigations?|get .{0,25} done|check(?:ed)? (?:your|the)? ?(?:levels?|count))\b", re.I)


_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10", "twelve": "12",
          "fourteen": "14", "fifteen": "15", "twenty": "20", "thirty": "30"}
_NUM = re.compile(r"\b(" + "|".join(_WORDS) + r")\b", re.I)


def _digits(text: str) -> str:
    """'for five days' and 'after one week' are said, not typed. 'a week' means one week."""
    text = _NUM.sub(lambda m: _WORDS[m.group(1).lower()], text)
    return re.sub(r"\b(?:for|after|in|x)\s+(?:a|an)\s+(week|month)\b", lambda m: m.group(0).rsplit(None, 2)[0] + " 1 " + m.group(1), text, flags=re.I)  # not "times a day"


def extract_rules(text: str) -> dict:
    sents = _sentences(_digits(text))
    complaints, diagnosis, advice, meds, tests = [], [], [], {}, []
    follow = None
    for s in sents:
        low = s.lower()
        for name, keys in SYMPTOMS.items():
            if any(k.lower() in low for k in keys) and name not in complaints:
                complaints.append(name)
        for pat in DIAG:
            m = pat.search(s)
            if m:
                d = m.group(1).strip().rstrip(" .")
                if d and d.lower() not in [x.lower() for x in diagnosis]:
                    diagnosis.append(d)
                break
        m = FOLLOW.search(s)
        if m:
            follow = _days(int(m.group(1)), m.group(2))
        if TEST_WORD.search(s) and not scan_text(s):
            for name in find_tests(s):
                if name.lower() not in [x.lower() for x in tests]:
                    tests.append(name)
        if ADVICE.search(s) and not scan_text(s) and s not in advice:
            advice.append(s)
        found = scan_text(s)
        for i, (drug, spoken, a, b) in enumerate(found):
            end = found[i + 1][2] if i + 1 < len(found) else len(s)
            seg = s[a:end]
            item = meds.setdefault(drug.generic, {"name": spoken, "generic": drug.generic, "dose_text": None, "times": [],
                                                   "duration_days": None, "food": None, "action": "start", "source_text": s})
            if STOP.search(s[max(0, a - 25):a + 5]):
                item["action"] = "stop"
            m = DOSE.search(seg)
            if m and not item["dose_text"]:
                item["dose_text"] = f"{m.group(1)} {m.group(2).lower()}"
            for pat, times in FREQ:
                if pat.search(seg) or (i == len(found) - 1 and pat.search(s)):
                    item["times"] = item["times"] or times
                    break
            m = DURATION.search(seg) or (DURATION.search(s) if len(found) == 1 else None)
            if m and not item["duration_days"]:
                n, u = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                item["duration_days"] = _days(int(n), u)
            for pat, label in FOOD:
                if pat.search(seg) or (len(found) == 1 and pat.search(s)):
                    item["food"] = label
    for it in meds.values():
        it["matched"] = True
        it["needs_review"] = [k for k, v in (("dose", it["dose_text"]), ("frequency", it["times"])) if not v] \
            if it["action"] == "start" else []
    return {"complaints": complaints, "diagnosis": diagnosis, "medicines": list(meds.values()), "advice": advice,
            "tests": tests, "follow_up_days": follow, "engine": "rules"}


_SCHEMA = {"type": "OBJECT", "properties": {
    "complaints": {"type": "ARRAY", "items": {"type": "STRING"}}, "diagnosis": {"type": "ARRAY", "items": {"type": "STRING"}},
    "advice": {"type": "ARRAY", "items": {"type": "STRING"}}, "follow_up_days": {"type": "INTEGER"},
    "tests": {"type": "ARRAY", "items": {"type": "STRING"}},
    "medicines": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "name": {"type": "STRING"}, "dose_text": {"type": "STRING"}, "times_per_day": {"type": "INTEGER"},
        "duration_days": {"type": "INTEGER"}, "food": {"type": "STRING"}, "action": {"type": "STRING"}},
        "required": ["name", "action"]}}}, "required": ["complaints", "diagnosis", "medicines", "advice"]}
_TIMES = {1: ["08:00"], 2: ["08:00", "20:00"], 3: ["08:00", "14:00", "20:00"], 4: ["07:00", "12:00", "17:00", "22:00"]}


def _food(raw: str | None) -> str | None:
    """Gemini answers in free words. Map to the values the app understands, or None."""
    t = (raw or "").lower().replace("_", " ")
    for pat, label in FOOD:
        if pat.search(t):
            return label
    return None


async def extract_gemini(text: str) -> dict:
    s = get_settings()
    body = {"contents": [{"parts": [{"text": "You are a clinical scribe. Read this doctor and patient conversation (any "
            "Indian language or mixed) and fill the schema in English. Use only what was said. Never invent a dose, "
            "drug, diagnosis or duration. Leave a field empty if it was not said. action is start or stop. tests are lab tests, scans or investigations the doctor asks the patient to get done. follow_up_days is the number of days until the review the doctor asks for (2 weeks is 14).\n\n" + text}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": _SCHEMA, "temperature": 0}}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(f"https://generativelanguage.googleapis.com/v1beta/models/{s.gemini_model}:generateContent",
                         headers={"x-goog-api-key": s.gemini_api_key}, json=body)
    r.raise_for_status()
    j = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
    meds = []
    for m in j.get("medicines", []):
        found = scan_text(m.get("name", ""))
        n = m.get("times_per_day") or 0
        meds.append({"name": m["name"], "generic": found[0][0].generic if found else None, "dose_text": m.get("dose_text") or None,
                     "times": _TIMES.get(n, []), "duration_days": m.get("duration_days") or None,
                     "food": _food(m.get("food")), "action": "stop" if m.get("action") == "stop" else "start",
                     "source_text": "", "matched": bool(found),
                     "needs_review": [k for k, v in (("dose", m.get("dose_text")), ("frequency", n)) if not v]
                     + ([] if found else ["unknown drug"])})
    rules = extract_rules(text)  # deterministic cross-check: keep what the rules found for tests and follow up
    tests = list(j.get("tests", []))
    have = {canon(x) or x.lower() for x in tests}
    for t in rules["tests"]:
        if (canon(t) or t.lower()) not in have:
            tests.append(t)
            have.add(canon(t) or t.lower())
    return {"complaints": j.get("complaints", []), "diagnosis": j.get("diagnosis", []), "medicines": meds,
            "advice": j.get("advice", []), "tests": tests, "follow_up_days": j.get("follow_up_days") or rules["follow_up_days"],
            "engine": "gemini"}


async def extract(text: str, model: bool = True) -> dict:
    """model=False keeps live updates on the free rule based reader. The model runs when the visit ends or on request,
    so one consult is one call, not one per spoken line (free tier quotas are small)."""
    if model and get_settings().gemini_api_key and text.strip():
        try:
            return await extract_gemini(text)
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            quota = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
            log.warning("gemini extraction failed, using rules: %s%s", type(exc).__name__, " (quota)" if quota else "")
            d = extract_rules(text)
            d["engine"] = "rules (gemini quota used up)" if quota else "rules (gemini failed)"
            return d
    return extract_rules(text)
