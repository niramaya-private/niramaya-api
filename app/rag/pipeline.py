"""Multi-step, cite-or-refuse assistant. See memory note dec-012-rag-citation-gate."""
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.drugs.catalog import scan_text
from app.models import Chunk, Patient
from app.providers import embed, openrouter, speech
from app.rag import guard, index
from app.safety import engine

log = logging.getLogger("niramaya.rag")
STOP = set("a an the and or of to in on at for with is are am was were be been do does did have has had i my me you your it this that what when "
           "which who how many much any all can could should would will shall there their his her about from by as not no yes please tell show give "
           "get got take patient patients they them their he she his hers".split())
SYN = {"medication": "medicine", "tablet": "medicine", "pill": "medicine", "drug": "medicine", "taking": "medicine", "taken": "medicine",
       "prescribed": "prescription", "report": "lab", "test": "lab", "result": "lab", "sugar": "glucose"}
WORD = re.compile(r"[\w.]+", re.UNICODE)
MIN_SCORE = 0.2


def norm(w: str) -> str:
    w = w.lower().strip(".")
    w = SYN.get(w, w)
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return SYN.get(w, w)


def content(text: str) -> set[str]:
    return {norm(w) for w in WORD.findall(text) if w.lower() not in STOP and (len(w) > 2 or w.isdigit())}


_MARKER = re.compile(r"\s*[\[(]\s*(\d+(?:\s*[,;]\s*\d+)*)\s*[\])]")


def strip_markers(text: str, cites: list[int]) -> str:
    """Models often write their fact numbers into the sentence, "(4)" or "[1, 2]". Those numbers are not claims, so they come out
    before the sentence is checked or shown. Only a marker that lists numbers the sentence itself cites is removed."""
    def drop(m: re.Match) -> str:
        nums = {int(n) for n in re.split(r"\s*[,;]\s*", m.group(1))}
        return "" if nums <= set(cites) else m.group(0)
    return _MARKER.sub(drop, text).strip()


def supported(sentence: str, cited: list[str]) -> bool:
    """Words and every number in a model written sentence must appear in the text it cites."""
    s, c = content(sentence), set().union(*[content(t) for t in cited]) if cited else set()
    if not s:
        return False
    nums = {w for w in s if any(ch.isdigit() for ch in w)}
    return nums <= c and len(s & c) / len(s) >= 0.6


_ANSWER_SCHEMA = {"type": "object", "properties": {"sentences": {"type": "array", "items": {"type": "object", "properties": {
    "text": {"type": "string"}, "cites": {"type": "array", "items": {"type": "integer"}}}, "required": ["text", "cites"], "additionalProperties": False}}},
    "required": ["sentences"], "additionalProperties": False}


async def _model_answer(question: str, facts: list[Chunk]) -> list[dict] | None:
    """Model written sentences with fact numbers, or None (no key, or the model failed) so the extractive path runs."""
    if not openrouter.configured():
        return None
    numbered = "\n".join(f"[{i + 1}] {c.text}" for i, c in enumerate(facts))
    prompt = ("Answer the patient's question using ONLY these numbered facts. Write short plain sentences. Every sentence "
              "must list the fact numbers it uses in the cites field only, never inside the sentence text. Do not add anything that is not in the facts. If the facts do not answer the question, return no sentences.\n\n"
              f"Facts:\n{numbered}\n\nQuestion: {question}")
    body = {"model": get_settings().openrouter_model, "temperature": 0, "max_tokens": get_settings().llm_max_tokens, "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": _ANSWER_SCHEMA}}}
    try:
        data = await openrouter.post("/chat/completions", body, timeout=45)
        return json.loads(data["choices"][0]["message"]["content"])["sentences"]
    except (openrouter.OpenRouterError, KeyError, IndexError, TypeError, ValueError):
        log.warning("model answer failed, using extractive")
        return None


def _step(name: str, detail: str = "") -> dict:
    return {"type": "step", "name": name, "detail": detail}


SECOND_PERSON = [("Medicine: the patient is taking", "You are taking"), ("Medicine: the patient stopped taking", "You stopped taking"),
                 ("The patient is taking", "You are taking"), ("The patient stopped taking", "You stopped taking"), ("If you take", "If you take")]


async def _finish(lang: str, intent: str, engine_name: str, kept: list[dict], cites: dict, trimmed: bool, viewer: str = "patient") -> AsyncIterator[dict]:
    translated = False
    for k in kept:
        text = k["text"]
        if viewer == "patient":  # speak to the patient, not about them
            for a, b in SECOND_PERSON:
                text = text.replace(a, b)
            k = {**k, "text": text}
        if lang != "en":
            text, ok = await speech.translate(text, "en", lang)
            translated = translated or ok
        yield {"type": "sentence", "text": text, "cites": k["cites"], "original": k["text"] if lang != "en" else None}
    items = {i: cites[i] for k in kept for i in k["cites"]}
    if viewer == "patient":  # the sources a patient reads are also addressed to them
        for c in items.values():
            for a, b in SECOND_PERSON:
                c["text"] = c["text"].replace(a, b)
    yield {"type": "citations", "items": items}
    yield {"type": "done", "intent": intent, "engine": engine_name, "language": lang, "translated": translated, "trimmed": trimmed,
           "disclaimer": guard.msg(lang, "disclaimer")}


async def run(patient_id: uuid.UUID, question: str, lang: str, viewer: str = "patient") -> AsyncIterator[dict]:
    """Yields events. The last one is always done, refusal, emergency or error."""
    q = question.strip()
    intent = guard.classify(q)
    yield _step("plan", intent)
    if intent == "emergency":
        yield {"type": "emergency", "message": guard.msg(lang, "emergency"), "disclaimer": guard.msg(lang, "disclaimer")}
        return
    if intent == "dose_change":
        yield {"type": "refusal", "code": "ADVICE_NOT_ALLOWED", "message": guard.msg(lang, "advice"), "disclaimer": guard.msg(lang, "disclaimer")}
        return
    qe, qt = q, False
    if lang != "en":
        qe, qt = await speech.translate(q, lang, "en")
    async with SessionLocal() as s:
        patient = await s.get(Patient, patient_id)
        if intent == "combo":
            yield _step("safety_check")
            drug = scan_text(qe)[0][0]
            res = await engine.check(s, patient.id, [engine.Item(drug.generic, drug.generic, "1 mg", ["08:00"], "start")])
            hits = [a for a in res["alerts"] if a["code"] not in ("INCOMPLETE", "UNKNOWN_DRUG")]
            cites, kept = {}, []
            for a in hits:
                cid = f"safety:{a['key']}"
                cites[cid] = {"source_type": "safety", "source_id": a["code"], "text": a["message"]}
                kept.append({"text": f"If you take {drug.generic}: {a['message']}", "cites": [cid]})
            if not hits:
                cid = "safety:checked"
                cites[cid] = {"source_type": "safety", "source_id": "checked", "text": f"Checked against: {', '.join(res['active']) or 'no current medicines'} and recorded allergies."}
                kept.append({"text": f"No problem between {drug.generic} and your current medicines or allergies was found in the small drug catalog. Please confirm with your doctor.", "cites": [cid]})
            async for ev in _finish(lang, "combo", f"safety ({res['engine']})", kept, cites, False, viewer):
                yield ev
            return
        yield _step("index")
        try:
            await index.sync(s, patient)
            qv = (await embed.embed([qe]))[0]
        except embed.EmbedError:
            yield {"type": "error", "code": "EMBEDDINGS_UNAVAILABLE", "message": guard.msg(lang, "unavailable")}
            return
        yield _step("retrieve")
        rows = (await s.execute(select(Chunk, Chunk.embedding.cosine_distance(qv).label("d")).where(Chunk.patient_id == patient_id)
                                .order_by("d").limit(12))).all()
        qtok = content(qe)
        scored = []
        for c, d in rows:
            shared = len(qtok & content(c.text))
            ov = min(1.0, shared / 2)  # two shared distinctive words is full marks, so a many-topic question is not diluted
            if shared > 0:  # evidence has to share words with the question
                scored.append((0.5 * (1 - float(d)) + 0.5 * ov, c))
        top = [c for sc, c in sorted(scored, key=lambda x: -x[0]) if sc >= MIN_SCORE][:5]
        yield _step("verify", f"{len(top)} facts")
        if not top:
            yield {"type": "refusal", "code": "NO_EVIDENCE", "message": guard.msg(lang, "no_evidence"), "disclaimer": guard.msg(lang, "disclaimer")}
            return
        cites = {str(c.id): {"source_type": c.source_type, "source_id": c.source_id, "text": c.text} for c in top}
        yield _step("answer")
        model = await _model_answer(qe, top)
        trimmed = False
        if model is None:
            engine_name = "extractive"
            kept = [{"text": c.text, "cites": [str(c.id)]} for c in top[:4]]
        else:
            engine_name, kept = "openrouter", []
            for m in model:
                ids = [str(top[i - 1].id) for i in m.get("cites", []) if 1 <= i <= len(top)]
                text = strip_markers(m["text"], m.get("cites", []))
                if ids and supported(text, [cites[i]["text"] for i in ids]):
                    kept.append({"text": text, "cites": ids})
                else:
                    trimmed = True
            if not kept:
                yield {"type": "refusal", "code": "NO_EVIDENCE", "message": guard.msg(lang, "no_evidence"), "disclaimer": guard.msg(lang, "disclaimer")}
                return
        yield _step("gate", f"{len(kept)} sentences")
        async for ev in _finish(lang, intent, engine_name, kept, cites, trimmed, viewer):
            yield ev


async def collect(events: AsyncIterator[dict]) -> dict:
    out = {"sentences": [], "citations": {}, "steps": [], "outcome": None}
    async for ev in events:
        t = ev["type"]
        if t == "step":
            out["steps"].append(ev["name"])
        elif t == "sentence":
            out["sentences"].append({"text": ev["text"], "cites": ev["cites"], "original": ev.get("original")})
        elif t == "citations":
            out["citations"] = ev["items"]
        else:
            out["outcome"] = t
            out.update({k: v for k, v in ev.items() if k != "type"})
    if out["outcome"] != "done":
        out["sentences"] = []  # never hand back partial text after a refusal or an error
    return out
