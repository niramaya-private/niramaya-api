"""The language model reader for a consult transcript (provider chain in app/providers/llm.py).
The model must cite the transcript line numbers behind every item. An item with no valid line, or whose only lines were
spoken by the patient (for orders), is dropped: the model may not invent. Medicines the rule reader found are added back."""
import json

from app.careplan.analytes import find_tests
from app.consults.extract import drop_unsupported, guessed_patient, ikey
from app.drugs.catalog import find_drug, scan_text
from app.procedures import catalogue
from app.providers import llm

SYSTEM = (
    "You are a clinical scribe. You read a numbered doctor and patient conversation (any Indian language or mixed) and reply with ONE JSON object and nothing else, "
    "all text in English. Use only what was said. Never invent a drug, dose, diagnosis, duration or procedure. Leave out anything not said. "
    "Speaker labels come from a program that guesses and are often wrong, because one microphone hears both people. A line marked Unsure may be the doctor "
    "giving an instruction or the patient speaking: decide from the words (take, give, start, stop, twice a day, after food, drink, avoid and test names are orders). "
    "A medicine the doctor says the patient can take, or should take, is an order too, even when the dose is missing. A medicine order can be spread over several lines (the name, then how often, then food): list all of those lines. "
    "Every item must carry \"lines\": the line numbers it came from. Orders (medicines, diagnosis, advice, tests, procedures, follow up) come from the Doctor, "
    "complaints and history from the Patient. Shape: {\"complaints\":[{\"text\":\"\",\"lines\":[0]}],\"history\":[...],\"examination\":[...],\"diagnosis\":[...],"
    "\"advice\":[...],\"tests\":[...],\"procedures\":[{\"name\":\"\",\"lines\":[0]}],"
    "\"medicines\":[{\"name\":\"\",\"dose_text\":\"500 mg\",\"times_per_day\":3,\"duration_days\":5,\"food\":\"after_food|before_food|with_food|empty_stomach|\","
    "\"route\":\"\",\"instructions\":\"\",\"action\":\"start|stop\",\"lines\":[0]}],\"follow_up_days\":null,\"follow_up_lines\":[0]}. "
    "Omit keys you have nothing for. follow_up_days is days until the review the doctor asks for (2 weeks is 14)."
)
TIMES = {1: ["08:00"], 2: ["08:00", "20:00"], 3: ["08:00", "14:00", "20:00"], 4: ["07:00", "12:00", "17:00", "22:00"]}
FOODS = {"after_food", "before_food", "with_food", "empty_stomach"}


def _json(text: str) -> dict:
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise llm.LLMUnavailable("LLM_UNAVAILABLE", "The model did not return JSON.")
    try:
        j = json.loads(text[a:b + 1])
    except ValueError as exc:
        raise llm.LLMUnavailable("LLM_UNAVAILABLE", "The model returned broken JSON.") from exc
    return j if isinstance(j, dict) else {}


def _lines(item, valid: dict[int, dict], clinician_only: bool) -> list[int]:
    raw = item.get("lines") if isinstance(item, dict) else None
    out = [n for n in (raw or []) if isinstance(n, int) and n in valid]
    if clinician_only:
        out = [n for n in out if valid[n]["speaker"] != "patient" or guessed_patient(valid[n])]
    return out


async def extract(segs: list[dict], rules: dict) -> dict:
    valid = {x["seq"]: x for x in segs if x["text"].strip()}
    who = {"doctor": "Doctor", "patient": "Patient"}
    label = lambda x: "Unsure" if x["speaker"] == "unknown" or guessed_patient(x) else who.get(x["speaker"], "Unsure")
    text = "\n".join(f"[{n}] {label(x)}: {x.get('orig') or x['text']}" for n, x in valid.items())  # the words as said
    res = await llm.chat([{"role": "user", "content": text}], system=SYSTEM, max_tokens=6000)  # a long consult returns a long JSON, and thinking shares this budget
    j = _json(res.text)
    src: dict[str, dict[str, list[int]]] = {k: {} for k in ("complaints", "history", "examination", "diagnosis", "advice", "tests", "medicines", "procedures", "follow_up")}
    out: dict = {"complaints": [], "history": [], "examination": [], "diagnosis": [], "advice": [], "tests": [], "medicines": [], "procedures": [], "engine": res.provider}
    for sec, clin in (("complaints", False), ("history", False), ("examination", False), ("diagnosis", True), ("advice", True), ("tests", True)):
        for it in j.get(sec) or []:
            name = (it.get("text") if isinstance(it, dict) else None) or ""
            ls = _lines(it, valid, clin)
            if name.strip() and ls and ikey(name) not in src[sec]:
                out[sec].append(name.strip())
                src[sec][ikey(name)] = ls
    for m in j.get("medicines") or []:
        name = (m.get("name") or "").strip() if isinstance(m, dict) else ""
        ls = _lines(m, valid, True)
        if not name or not ls:
            continue
        found = scan_text(name)
        d = found[0][0] if found else find_drug(name)
        said = " ".join(f"{valid[n]['text']} {valid[n].get('orig') or ''}" for n in ls).lower()
        latin = any("a" <= ch <= "z" for ch in said)
        if latin and name.lower() not in said and not (d and any(x[0].generic == d.generic for x in scan_text(said))):
            continue  # the cited lines never say this medicine: the model made it up
        n = m.get("times_per_day") if isinstance(m.get("times_per_day"), int) else 0
        dose = (m.get("dose_text") or "").strip() or None
        dur = m.get("duration_days") if isinstance(m.get("duration_days"), int) and 1 <= m["duration_days"] <= 365 else None
        item = {"name": name, "generic": d.generic if d else None, "dose_text": dose, "times": TIMES.get(n, []), "duration_days": dur,
                "food": m.get("food") if m.get("food") in FOODS else None, "action": "stop" if m.get("action") == "stop" else "start",
                "route": (m.get("route") or "").strip() or None, "instructions": (m.get("instructions") or "").strip()[:300] or None,
                "matched": d is not None, "source_text": "", "source_seqs": ls,
                "needs_review": [k for k, v in (("dose", dose), ("frequency", n)) if not v] + ([] if d else ["unknown drug"])}
        if any(guessed_patient(valid[i]) for i in ls):
            item["speaker_unverified"] = True
            item["needs_review"].append("speaker_unverified")  # shown now; draftmerge.review() keeps it on later saves. Kept on the medicine: draftmerge.review() recomputes needs_review from stored fields
        out["medicines"].append(item)
        src["medicines"][ikey(item["generic"] or name)] = ls
    for r in rules["medicines"]:  # what the rule reader found and the model missed stays, with its own lines
        k = ikey(r.get("generic") or r["name"])
        if k not in src["medicines"]:
            out["medicines"].append(r)
            src["medicines"][k] = r.get("source_seqs", [])
    for p in j.get("procedures") or []:
        name = (p.get("name") or "").strip() if isinstance(p, dict) else ""
        ls = _lines(p, valid, True)
        if not (name and ls):
            continue
        hit = catalogue.match(name) or next(iter([q for q, _w in catalogue.find_in_text(name)]), None)
        pid = hit["id"] if hit else None
        if any((q.get("procedure_id") or ikey(q["name"])) == (pid or ikey(name)) for q in out["procedures"]):
            continue
        out["procedures"].append({"name": hit["name"] if hit else name, "procedure_id": pid, "matched": hit is not None})
        src["procedures"][pid or ikey(name)] = ls
    for q in rules["procedures"]:
        if all(x.get("procedure_id") != q["procedure_id"] for x in out["procedures"]):
            out["procedures"].append(q)
            src["procedures"][q["procedure_id"]] = rules["sources"]["procedures"].get(q["procedure_id"], [])
    for t in rules["tests"]:
        if ikey(t) not in {ikey(x) for x in out["tests"]} and not any(ikey(t) in {ikey(n) for n in find_tests(x)} for x in out["tests"]):
            out["tests"].append(t)
            src["tests"][ikey(t)] = rules["sources"]["tests"].get(ikey(t), [])
    fu = j.get("follow_up_days")
    fl = _lines({"lines": j.get("follow_up_lines")}, valid, True)
    if isinstance(fu, int) and 1 <= fu <= 365 and fl:
        out["follow_up_days"], src["follow_up"]["follow_up"] = fu, fl
    elif rules["follow_up_days"]:
        out["follow_up_days"], src["follow_up"]["follow_up"] = rules["follow_up_days"], rules["sources"]["follow_up"].get("follow_up", [])
    else:
        out["follow_up_days"] = None
    out["sources"] = src
    return drop_unsupported(out)
