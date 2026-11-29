"""Turns a consult transcript into a structured draft. Rules by default, the language model chain when a key is set.
Whatever produces the draft, the result is checked against the drug catalog and stays a draft until a doctor confirms."""
import logging
import re

from app.careplan.analytes import find_tests
from app.drugs.catalog import scan_text
from app.procedures import catalogue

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
    "piles": ["piles", "haemorrhoid", "hemorrhoid", "bawasir", "बवासीर"],
    "constipation": ["constipation", "not able to pass stool", "कब्ज", "kabz"],
    "diarrhoea": ["diarrhoea", "diarrhea", "loose motion", "loose stools", "दस्त"],
    "cold": ["common cold", "runny nose", "blocked nose", "jukam", "जुकाम"],
    "acidity": ["acidity", "heartburn", "acid reflux", "एसिडिटी", "अम्लता"],
}
DIAG = [re.compile(p, re.I) for p in (
    r"diagnos(?:is|ed)(?: is| with| as|:)?\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and | with )",
    r"suffering from\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and )",
    r"this (?:looks like|is|seems like)\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and )",
    r"likely\s+([A-Za-z0-9 \-]{3,60}?)(?=[.,;\n]|$| and )",
    r"निदान[:\s]+([^\.\n,;]{3,60})",
    r"\byou (?:have|are suffering from|seem to have|got) (?:a |an )?((?:viral|bacterial|acute|chronic|seasonal)?[A-Za-z \-]{3,40}?(?:fever|infection|flu|cold|piles|asthma|diabetes|hypertension|migraine|gastritis|typhoid|malaria|dengue|pneumonia|bronchitis|sinusitis|allergy|anaemia|anemia|arthritis|constipation|diarrhoea|diarrhea|acidity|ulcer|tonsillitis|pharyngitis|jaundice|hepatitis|thyroid))(?=[.,;\n]|$| and )",
)]
DOSE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|mcg|g|ml|iu|units?)\b", re.I)
DURATION = re.compile(r"(?:for|x)\s*(\d+)\s*(day|days|week|weeks|month|months)\b|(\d+)\s*(day|days|week|weeks|month|months)\b", re.I)
FOLLOW = re.compile(r"(?:review|follow[- ]?up|come back|see me)[^.]{0,30}?(?:after|in)\s+(\d+)\s*(day|days|week|weeks)|(?:for|in|after)\s+(\d+)\s*(day|days|week|weeks)\s+(?:and\s+)?(?:then\s+)?(?:come back|follow[- ]?up|review|see me)", re.I)
STOP = re.compile(r"\b(stop|discontinue|do not take|no need of|avoid taking)\b", re.I)
ADVICE = re.compile(r"\b(advise|advice|avoid|drink|rest|diet|exercise|walk|follow[- ]?up|review|come back|reduce|monitor|check)\b", re.I)
FREQ = [
    (re.compile(r"\b(thrice|three times|3 times|3x|tds|tid|1-1-1|three times a day)\b", re.I), ["08:00", "14:00", "20:00"]),
    (re.compile(r"\b(twice|two times|2 times|2x|bd|bid|1-0-1|twice a day|morning and (?:night|evening))\b", re.I), ["08:00", "20:00"]),
    (re.compile(r"\b(four times|4 times|4x|qid|qds)\b", re.I), ["07:00", "12:00", "17:00", "22:00"]),
    (re.compile(r"\b(at night|bedtime|hs|0-0-1|night)\b", re.I), ["21:00"]),
    (re.compile(r"\b(once|od|1-0-0|once a day|daily|every morning|morning)\b", re.I), ["08:00"]),
]
N_TIMES = re.compile(r"\b(\d{1,2})\s*times\b(?!\s*(?:a|per|each|every)\s*(?:week|month))", re.I)


def times_for(n: int) -> list[str]:
    """Clock times for n doses a day. Up to four are the usual slots, more are spread evenly from 07:00 to 22:00."""
    fixed = {1: ["08:00"], 2: ["08:00", "20:00"], 3: ["08:00", "14:00", "20:00"], 4: ["07:00", "12:00", "17:00", "22:00"]}
    if n in fixed:
        return fixed[n]
    if 5 <= n <= 8:
        step = 15 * 60 / (n - 1)
        return [f"{(420 + round(i * step)) // 60:02d}:{(420 + round(i * step)) % 60:02d}" for i in range(n)]
    return []


FOOD = [(re.compile(r"after (?:food|meals?)", re.I), "after_food"), (re.compile(r"before (?:food|meals?)", re.I), "before_food"),
        (re.compile(r"(?:with|during) (?:food|meals?)", re.I), "with_food"), (re.compile(r"empty stomach", re.I), "empty_stomach")]


ORDER = re.compile(r"\b(prescrib\w*|prescription|writ(?:e|ing) (?:you|down)|give|giving|start|starting|put you on|continue|stop|discontinue|add|advise|recommend|tablets?|capsules?|syrup|injection|ointment|cream|lijiye|le lijiye)\b|लीजिए|दवा", re.I)
TAKES = re.compile(r"\b(i take|i am taking|i'm taking|i was taking|i have been taking|i took|do you take|are you taking|have you taken|she takes|he takes)\b", re.I)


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
            follow = _days(int(m.group(1) or m.group(3)), m.group(2) or m.group(4))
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
            if m:  # a later line for the same medicine is the doctor changing it: the later dose wins
                item["dose_text"] = f"{m.group(1)} {m.group(2).lower()}"
            n = N_TIMES.search(seg) or (N_TIMES.search(s) if i == len(found) - 1 else None)
            if n and times_for(int(n.group(1))):
                item["times"] = times_for(int(n.group(1)))
            else:
                for pat, times in FREQ:
                    if pat.search(seg) or (i == len(found) - 1 and pat.search(s)):
                        item["times"] = times
                        break
            m = DURATION.search(seg) or (DURATION.search(s) if len(found) == 1 else None)
            if m:
                n, u = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                item["duration_days"] = _days(int(n), u)
            for pat, label in FOOD:
                if pat.search(seg) or (len(found) == 1 and pat.search(s)):
                    item["food"] = label
    # a drug name alone is not an order: "I take warfarin" or "have you taken ibuprofen" prescribes nothing
    meds = {k: it for k, it in meds.items() if it["dose_text"] or it["times"] or it["duration_days"] or (ORDER.search(it["source_text"]) and not TAKES.search(it["source_text"]))}
    for it in meds.values():
        it["matched"] = True
        it["needs_review"] = [k for k, v in (("dose", it["dose_text"]), ("frequency", it["times"])) if not v] \
            if it["action"] == "start" else []
    return {"complaints": complaints, "diagnosis": diagnosis, "medicines": list(meds.values()), "advice": advice,
            "tests": tests, "follow_up_days": follow, "engine": "rules"}



# ---- spec 0027: sources, speakers, procedures, history and examination ----
ROUTE = [(re.compile(r"\b(inhaler|inhale|nebuli[sz]\w*|puffs?)\b", re.I), "inhaled"), (re.compile(r"\b(cream|ointment|gel|lotion|apply|topical)\b", re.I), "topical"),
         (re.compile(r"\b(injection|inj|syringe|shot)\b", re.I), "injection"), (re.compile(r"\b(drops?|eye drop|ear drop)\b", re.I), "drops")]
EXAM = re.compile(r"\b(on examination|examin\w+|bp (?:is|of)?\s*\d|blood pressure (?:is|of)?\s*\d|pulse (?:is|of)?\s*\d|temperature (?:is|of)?\s*\d|spo2|oxygen (?:level|saturation)|"
                  r"chest is clear|throat (?:is|looks|shows)|lungs? (?:are|is|sound)|abdomen (?:is|soft)|auscultat\w+|heart sounds?|no (?:swelling|rash) (?:seen|noted))", re.I)
HIST = re.compile(r"\b(since (?:yesterday|last|\d+)|for (?:the last )?\d+ (?:days?|weeks?|months?)|history of|known (?:case|patient) of|i (?:take|am taking|'m taking)|"
                  r"allergic to|allergy to|had (?:a )?(?:surgery|operation)|runs in (?:the )?family|last (?:week|month|year))", re.I)
BODY = "knee|back|neck|shoulder|ankle|joint|joints|leg|legs|hand|foot|ear|tooth|eye|eyes|hip|wrist|elbow|jaw|muscle|stomach|throat|chest|head|arm|finger|toe"
PAINFUL = [re.compile(r"\bmy (" + BODY + r")\b[^.]{0,12}\b(?:hurts?|paining|aching|is sore)\b", re.I), re.compile(r"\b(" + BODY + r") (?:pain|ache)\b", re.I)]
QUESTION = re.compile(r"\?\s*$")
NEGATED = re.compile(r"\b(no|not|without|never|nahi|don't have|do not have|denies|free of)\b(?:(?!\bbut\b)[^.,;]){0,25}$", re.I)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", _digits(s).lower()).strip()


def ikey(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _word(w: str, t: str) -> bool:
    return bool(re.search(r"(?<![\w])" + re.escape(w.lower()) + r"(?![\w])", t))


def guessed_patient(x: dict) -> bool:
    """A line a program labelled Patient (guess, voice or cluster). One microphone hears both people, so the doctor's own orders are
    often labelled Patient. Only a label the doctor set by hand, or a typed line, is trusted to exclude a line from the orders."""
    return x["speaker"] == "patient" and x.get("by") in ("guess", "cluster", "voice")


def _seqs(segs: list[dict], pred) -> list[int]:
    return [x["seq"] for x in segs if pred(x)]


def extract_rules_segments(segs: list[dict]) -> dict:
    """segs: [{seq, speaker, text}]. The deterministic reader, with the transcript line numbers every item came from.
    A line the doctor marked as Patient by hand never turns into a medicine, diagnosis, advice, test or follow up. A line only guessed to be
    the patient's still can, and the medicines from it are flagged for the doctor to check."""
    clin = [x for x in segs if (x["speaker"] != "patient" or guessed_patient(x)) and x["text"].strip()]
    r = extract_rules("\n".join(x["text"] for x in clin)) if clin else extract_rules("")
    src: dict[str, dict[str, list[int]]] = {k: {} for k in ("complaints", "history", "examination", "diagnosis", "advice", "tests", "medicines", "procedures", "follow_up")}

    complaints, history, exam = [], [], []
    for x in segs:
        if not x["text"].strip():
            continue
        asked = x["speaker"] == "doctor" and bool(QUESTION.search(x["text"].strip()))
        if not asked:
            for sent in _sentences(_digits(x["text"])):
                low = sent.lower()
                if x["speaker"] == "doctor" and QUESTION.search(sent):  # "Any breathlessness?" asks, it does not say
                    continue
                for pat in PAINFUL:
                    m = pat.search(low)
                    if m and not NEGATED.search(low[:m.start()]):
                        name = f"{m.group(1).lower()} pain"
                        if name not in complaints and name not in ("chest pain", "stomach pain", "throat pain", "head pain"):
                            complaints.append(name)
                        if name in complaints and x["seq"] not in src["complaints"].setdefault(ikey(name), []):
                            src["complaints"][ikey(name)].append(x["seq"])
                for name, keys in SYMPTOMS.items():
                    at = [low.find(k.lower()) for k in keys if k.lower() in low]
                    if at and not NEGATED.search(low[:min(at)]):  # "no chest pain" is not a complaint
                        if name not in complaints:
                            complaints.append(name)
                        if x["seq"] not in src["complaints"].setdefault(ikey(name), []):
                            src["complaints"][ikey(name)].append(x["seq"])
        for sent in _sentences(_digits(x["text"])):
            if x["speaker"] != "doctor" and HIST.search(sent) and not asked:
                sent = re.sub(r"^\s*(?:doctor|sir|madam)[,.]?\s+", "", sent, flags=re.I)
                k = ikey(sent)
                if k not in src["history"]:
                    history.append(sent)
                src["history"].setdefault(k, []).append(x["seq"])
            if x["speaker"] != "patient" and EXAM.search(sent):
                k = ikey(sent)
                if k not in src["examination"]:
                    exam.append(sent)
                src["examination"].setdefault(k, []).append(x["seq"])
    for d in r["diagnosis"]:
        src["diagnosis"][ikey(d)] = _seqs(clin, lambda x, d=d: d.lower() in _norm(x["text"]))
    for a in r["advice"]:
        src["advice"][ikey(a)] = _seqs(clin, lambda x, a=a: a.lower() in _norm(x["text"]))
    for tname in r["tests"]:
        src["tests"][ikey(tname)] = _seqs(clin, lambda x, tname=tname: tname.lower() in [n.lower() for n in find_tests(x["text"])])
    for m in r["medicines"]:
        g = m.get("generic")
        seqs = _seqs(clin, lambda x, m=m, g=g: _word(m["name"], _norm(x["text"])) or any(d.generic == g for d, *_ in scan_text(x["text"])))
        m["source_seqs"] = seqs
        src["medicines"][ikey(g or m["name"])] = seqs
        m["route"] = next((lab for pat, lab in ROUTE if pat.search(m.get("source_text") or "")), None)
        if any(guessed_patient(x) for x in clin if x["seq"] in seqs):
            m["speaker_unverified"] = True
            m["needs_review"] = [*m.get("needs_review", []), "speaker_unverified"]  # shown now; draftmerge.review() keeps it on later saves. Kept on the medicine: draftmerge.review() recomputes needs_review from stored fields
        m["instructions"] = None
    if r["follow_up_days"]:
        src["follow_up"]["follow_up"] = _seqs(clin, lambda x: bool(FOLLOW.search(_digits(x["text"]))))

    procs = []
    for x in clin:
        for sent in _sentences(x["text"]):
            if QUESTION.search(sent):
                continue
            for p, _w in catalogue.find_in_text(sent):
                if all(q["procedure_id"] != p["id"] for q in procs):
                    procs.append({"name": p["name"], "procedure_id": p["id"], "matched": True})
                src["procedures"].setdefault(p["id"], [])
                if x["seq"] not in src["procedures"][p["id"]]:
                    src["procedures"][p["id"]].append(x["seq"])
    out = {"complaints": complaints, "history": history, "examination": exam, "diagnosis": r["diagnosis"], "medicines": r["medicines"],
           "advice": r["advice"], "tests": r["tests"], "follow_up_days": r["follow_up_days"], "procedures": procs, "sources": src, "engine": "rules"}
    return drop_unsupported(out)


def drop_unsupported(d: dict) -> dict:
    """Never invent: an item with no transcript line behind it is removed, whoever produced it."""
    src = d["sources"]
    for sec in ("complaints", "history", "examination", "diagnosis", "advice", "tests"):
        d[sec] = [x for x in d[sec] if src.get(sec, {}).get(ikey(x))]
    d["medicines"] = [m for m in d["medicines"] if src["medicines"].get(ikey(m.get("generic") or m["name"]))]
    # One line per medicine: the model sometimes lists a brand and its generic as two lines. Keep the first and fill its blanks from the rest.
    merged: dict[str, dict] = {}
    for m in d["medicines"]:
        k = ikey(m.get("generic") or m["name"])
        if k in merged:
            merged[k].update({f: v for f, v in m.items() if v not in (None, "", []) and merged[k].get(f) in (None, "", [])})
        else:
            merged[k] = m
    d["medicines"] = list(merged.values())
    d["procedures"] = [p for p in d["procedures"] if src["procedures"].get(p.get("procedure_id") or ikey(p["name"]))]
    if d.get("follow_up_days") and not src.get("follow_up", {}).get("follow_up"):
        d["follow_up_days"] = None
    return d


async def extract_segments(segs: list[dict], model: bool = True, notices: list[str] | None = None) -> dict:
    """model=False keeps live updates on the free rule reader. The language model runs when the visit ends or on request,
    so one consult is one call, not one per spoken line. Quota and failures fall back to the rules and say so."""
    rules = extract_rules_segments(segs)
    rules["notices"] = list(notices or [])
    if not (model and any(x["text"].strip() for x in segs)):
        return rules
    from app.consults import extract_llm
    from app.providers.llm import LLMUnavailable, provider_name
    if provider_name() == "fake":
        rules["notices"].append("model_not_configured")
        return rules
    try:
        out = await extract_llm.extract(segs, rules)
        out["notices"] = list(rules["notices"])
        return out
    except LLMUnavailable as exc:
        log.warning("llm extraction failed (%s), using rules", exc.code)
        rules["engine"] = "rules (model quota used up)" if exc.code == "LLM_QUOTA" else "rules (model failed)"
        rules["notices"].append("model_quota" if exc.code == "LLM_QUOTA" else "model_failed")
        return rules
