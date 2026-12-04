"""Procedure catalogue and rule vocabulary. A starting set written for the prototype, NOT clinician reviewed.
Every rule carries an id and reviewed=False so the screens can say so honestly (spec 0020)."""

import re

RULESET = {"engine": "proc-1.0", "reviewed": False, "owner": "unassigned", "note": "Starting rules written for a prototype. Not reviewed by a clinician."}

# agent word lists: what a recorded allergy has to contain to count as this agent
AGENTS = {
    "latex": ["latex", "rubber"],
    "iodine": ["iodine", "iodinated", "contrast", "povidone", "betadine"],
    "local_anaesthetic": ["lidocaine", "lignocaine", "bupivacaine", "procaine", "novocaine", "local anaesthetic", "local anesthetic", "caine"],
    "general_anaesthetic": ["propofol", "sevoflurane", "isoflurane", "general anaesthe", "general anesthe", "anaesthe", "anesthe"],
    "penicillin": ["penicillin", "amoxicillin", "ampicillin", "cloxacillin", "amoxiclav", "augmentin", "cephalosporin", "cefazolin"],
    "adhesive": ["adhesive", "tape", "plaster"],
    "chlorhexidine": ["chlorhexidine", "hibiscrub"],
    "egg_soy": ["egg", "soy"],
    "nsaid": ["ibuprofen", "diclofenac", "naproxen", "ketorolac", "aspirin", "nsaid"],
    "opioid": ["morphine", "codeine", "tramadol", "fentanyl", "opioid"],
}
AGENT_LABEL = {"latex": "latex", "iodine": "iodine contrast", "local_anaesthetic": "local anaesthetic", "general_anaesthetic": "general anaesthetic",
               "penicillin": "penicillin type antibiotic", "adhesive": "adhesive tape", "chlorhexidine": "chlorhexidine", "egg_soy": "egg or soy (propofol)",
               "nsaid": "an anti inflammatory painkiller", "opioid": "an opioid painkiller"}

# medicine classes that matter before a procedure
HOLD = {
    "anticoagulant": ["warfarin", "acenocoumarol", "nicoumalone", "apixaban", "rivaroxaban", "dabigatran", "edoxaban", "heparin", "enoxaparin"],
    "antiplatelet": ["aspirin", "clopidogrel", "prasugrel", "ticagrelor", "cilostazol"],
    "nsaid": ["ibuprofen", "diclofenac", "naproxen", "aceclofenac", "etoricoxib", "ketorolac"],
    "metformin": ["metformin"],
    "sglt2": ["dapagliflozin", "empagliflozin", "canagliflozin"],
    "steroid": ["prednisolone", "prednisone", "dexamethasone", "methylprednisolone", "hydrocortisone"],
    "insulin": ["insulin", "glargine", "lispro", "aspart"],
}
HOLD_LABEL = {"anticoagulant": "blood thinner", "antiplatelet": "antiplatelet medicine", "nsaid": "anti inflammatory painkiller", "metformin": "metformin",
              "sglt2": "SGLT2 diabetes medicine", "steroid": "steroid", "insulin": "insulin"}

CONDITIONS = {
    "diabetes": ["diabet", "t2dm", "t1dm"], "ckd": ["kidney", "ckd", "renal"], "heart": ["heart", "cardiac", "coronary", "arrhythmia", "atrial fib", "myocardial"],
    "bleeding": ["bleeding", "haemophilia", "hemophilia", "thrombocytop", "willebrand"], "asthma": ["asthma", "copd"], "epilepsy": ["epilep", "seizure"],
    "pregnancy": ["pregnan", "antenatal"], "thyroid": ["thyroid"], "hypertension": ["hypertens", "high blood pressure"],
}
COND_LABEL = {"diabetes": "diabetes", "ckd": "kidney disease", "heart": "heart disease", "bleeding": "a bleeding disorder", "asthma": "asthma or COPD",
              "epilepsy": "epilepsy", "pregnancy": "pregnancy", "thyroid": "a thyroid condition", "hypertension": "high blood pressure"}

LAB_WORDS = {"creatinine": ["creatinine"], "egfr": ["egfr", "gfr"], "hb": ["haemoglobin", "hemoglobin", "hb"], "platelets": ["platelet"], "inr": ["inr"], "glucose": ["glucose", "fbs", "rbs", "sugar"]}
LAB_LABEL = {"creatinine": "Creatinine", "egfr": "Kidney function (eGFR)", "hb": "Haemoglobin", "platelets": "Platelets", "inr": "INR (clotting)", "glucose": "Blood glucose"}


def _p(id_, name, cat, aliases=(), uses=(), hold=(), cond=(), labs=(), lat=False, bleed="low", fasting=False):
    return {"id": id_, "name": name, "category": cat, "aliases": list(aliases), "uses": list(uses), "hold": list(hold), "conditions": list(cond),
            "labs": list(labs), "laterality": lat, "bleeding": bleed, "fasting": fasting}


_SURG = ("latex", "chlorhexidine", "adhesive")
PROCEDURES = [
    _p("PROC-KNEE-ARTH", "Knee arthroscopy", "surgery", ["arthroscopy knee", "knee scope"], _SURG + ("local_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "nsaid", "metformin", "sglt2"], ["bleeding", "diabetes", "heart"], ["hb", "platelets", "inr", "glucose"], True, "high", True),
    _p("PROC-KNEE-REPL", "Total knee replacement", "surgery", ["knee replacement", "tkr"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "nsaid", "metformin", "sglt2", "steroid"], ["bleeding", "diabetes", "heart", "ckd"], ["hb", "platelets", "inr", "egfr", "glucose"], True, "high", True),
    _p("PROC-HIP-REPL", "Total hip replacement", "surgery", ["hip replacement", "thr"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "nsaid", "metformin", "sglt2", "steroid"], ["bleeding", "diabetes", "heart", "ckd"], ["hb", "platelets", "inr", "egfr", "glucose"], True, "high", True),
    _p("PROC-APPEND", "Appendicectomy", "surgery", ["appendectomy", "appendix removal"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "metformin", "sglt2"], ["bleeding", "diabetes", "heart", "pregnancy"], ["hb", "platelets", "glucose"], False, "moderate", True),
    _p("PROC-CHOLECYS", "Cholecystectomy", "surgery", ["gallbladder removal", "lap chole"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "metformin", "sglt2"], ["bleeding", "diabetes", "heart", "pregnancy"], ["hb", "platelets", "inr", "glucose"], False, "moderate", True),
    _p("PROC-HERNIA", "Hernia repair", "surgery", ["hernioplasty"], _SURG + ("general_anaesthetic", "local_anaesthetic"), ["anticoagulant", "antiplatelet", "metformin", "sglt2"], ["bleeding", "diabetes", "heart"], ["hb", "platelets", "glucose"], True, "moderate", True),
    _p("PROC-CSECTION", "Caesarean section", "surgery", ["c section", "cesarean"], _SURG + ("general_anaesthetic", "local_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet"], ["bleeding", "diabetes", "heart", "hypertension"], ["hb", "platelets"], False, "high", True),
    _p("PROC-CATARACT", "Cataract surgery", "surgery", ["cataract"], ("local_anaesthetic", "iodine"), ["anticoagulant"], ["diabetes"], ["glucose"], True, "low"),
    _p("PROC-TONSIL", "Tonsillectomy", "surgery", ["tonsil removal"], _SURG + ("general_anaesthetic",), ["anticoagulant", "antiplatelet", "nsaid"], ["bleeding", "asthma"], ["hb", "platelets", "inr"], False, "high", True),
    _p("PROC-SPINE", "Spinal surgery", "surgery", ["laminectomy", "discectomy"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "nsaid", "steroid"], ["bleeding", "diabetes", "heart"], ["hb", "platelets", "inr", "glucose"], True, "high", True),
    _p("PROC-CABG", "Coronary bypass surgery", "surgery", ["cabg", "bypass surgery"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "metformin", "sglt2"], ["bleeding", "diabetes", "ckd"], ["hb", "platelets", "inr", "egfr", "creatinine", "glucose"], False, "high", True),
    _p("PROC-GA", "General anaesthesia", "anaesthesia", ["general anesthesia"], ("general_anaesthetic", "egg_soy", "latex"), ["metformin", "sglt2", "insulin", "steroid"], ["asthma", "heart", "diabetes", "epilepsy", "pregnancy"], ["hb", "glucose"], False, "low", True),
    _p("PROC-SPINAL", "Spinal or epidural anaesthesia", "anaesthesia", ["epidural", "spinal block"], ("local_anaesthetic", "chlorhexidine", "latex"), ["anticoagulant", "antiplatelet", "nsaid"], ["bleeding", "heart"], ["platelets", "inr"], False, "high"),
    _p("PROC-LA", "Local anaesthetic infiltration", "anaesthesia", ["local anaesthesia", "local block"], ("local_anaesthetic", "latex"), ["anticoagulant"], ["heart", "epilepsy"], [], False, "low"),
    _p("PROC-INJ-JOINT", "Joint steroid injection", "injection", ["intra articular injection", "knee injection"], ("local_anaesthetic", "chlorhexidine", "latex"), ["anticoagulant", "steroid"], ["diabetes", "bleeding"], ["glucose", "platelets"], True, "moderate"),
    _p("PROC-IM-INJ", "Intramuscular injection", "injection", ["im injection"], ("latex",), ["anticoagulant"], ["bleeding"], [], False, "low"),
    _p("PROC-IV-ABX", "Intravenous antibiotic", "injection", ["iv antibiotic", "antibiotic drip"], ("penicillin", "latex"), [], ["ckd", "pregnancy"], ["creatinine"], False, "low"),
    _p("PROC-BLOODTX", "Blood transfusion", "injection", ["transfusion"], ("latex",), [], ["heart", "ckd"], ["hb"], False, "low"),
    _p("PROC-CT-CONTRAST", "CT scan with contrast", "imaging", ["contrast ct", "ct with dye"], ("iodine",), ["metformin"], ["ckd", "pregnancy", "diabetes", "thyroid", "asthma"], ["creatinine", "egfr"], False, "low"),
    _p("PROC-ANGIO", "Coronary angiography", "imaging", ["angiogram", "cath lab"], ("iodine", "latex", "local_anaesthetic"), ["metformin", "anticoagulant", "antiplatelet", "sglt2"], ["ckd", "pregnancy", "diabetes", "bleeding"], ["creatinine", "egfr", "inr", "platelets"], False, "moderate", True),
    _p("PROC-MRI-CONTRAST", "MRI with gadolinium contrast", "imaging", ["contrast mri"], (), [], ["ckd", "pregnancy"], ["egfr"], False, "low"),
    _p("PROC-XRAY", "X ray", "imaging", ["radiograph"], (), [], ["pregnancy"], [], True, "low"),
    _p("PROC-ENDOSCOPY", "Upper GI endoscopy", "endoscopy", ["gastroscopy", "ogd"], ("local_anaesthetic", "latex"), ["anticoagulant", "antiplatelet", "metformin"], ["bleeding", "heart", "asthma"], ["hb", "platelets", "inr"], False, "moderate", True),
    _p("PROC-COLONO", "Colonoscopy", "endoscopy", ["colon scope"], ("latex",), ["anticoagulant", "antiplatelet", "metformin", "sglt2"], ["bleeding", "diabetes", "ckd"], ["hb", "platelets", "inr", "egfr"], False, "moderate", True),
    _p("PROC-BIOPSY", "Biopsy", "surgery", ["tissue biopsy"], ("local_anaesthetic", "latex", "chlorhexidine"), ["anticoagulant", "antiplatelet", "nsaid"], ["bleeding"], ["platelets", "inr"], True, "moderate"),
    _p("PROC-DENT-EXT", "Dental extraction", "dental", ["tooth extraction", "tooth removal"], ("local_anaesthetic", "latex", "penicillin"), ["anticoagulant", "antiplatelet", "steroid"], ["bleeding", "heart", "diabetes"], ["inr", "glucose"], True, "moderate"),
    _p("PROC-DENT-RCT", "Root canal treatment", "dental", ["rct", "endodontic"], ("local_anaesthetic", "latex"), ["anticoagulant"], ["heart", "diabetes"], [], True, "low"),
    _p("PROC-DENT-IMPL", "Dental implant", "dental", ["tooth implant"], ("local_anaesthetic", "latex", "penicillin"), ["anticoagulant", "antiplatelet", "steroid"], ["bleeding", "diabetes", "heart"], ["glucose", "inr"], True, "moderate"),
    _p("PROC-SUTURE", "Wound suturing", "surgery", ["stitches", "laceration repair"], ("local_anaesthetic", "latex", "adhesive"), ["anticoagulant"], ["diabetes"], [], True, "low"),
    _p("PROC-IND", "Incision and drainage", "surgery", ["abscess drainage", "i and d"], ("local_anaesthetic", "latex", "adhesive"), ["anticoagulant"], ["diabetes"], ["glucose"], True, "low"),
    _p("PROC-CAST", "Plaster cast or splint", "surgery", ["casting", "splinting"], ("latex", "adhesive"), [], [], [], True, "low"),
    _p("PROC-VACCINE", "Vaccination", "injection", ["vaccine", "immunisation"], ("latex", "egg_soy"), ["steroid"], ["bleeding", "pregnancy"], [], True, "low"),
    _p("PROC-DIALYSIS-ACCESS", "Dialysis access surgery", "surgery", ["av fistula"], _SURG + ("local_anaesthetic",), ["anticoagulant", "antiplatelet"], ["ckd", "heart"], ["hb", "platelets"], True, "moderate"),
    _p("PROC-THYROIDECTOMY", "Thyroidectomy", "surgery", ["thyroid surgery"], _SURG + ("general_anaesthetic",), ["anticoagulant", "antiplatelet"], ["thyroid", "heart", "bleeding"], ["hb", "platelets", "inr"], False, "high", True),
    _p("PROC-HYSTERECTOMY", "Hysterectomy", "surgery", ["womb removal"], _SURG + ("general_anaesthetic", "penicillin"), ["anticoagulant", "antiplatelet", "metformin", "sglt2"], ["bleeding", "diabetes", "heart"], ["hb", "platelets", "glucose"], False, "high", True),
    _p("PROC-CYSTOSCOPY", "Cystoscopy", "endoscopy", ["bladder scope"], ("latex", "local_anaesthetic", "penicillin"), ["anticoagulant"], ["ckd"], [], False, "low"),
    _p("PROC-CHEMO", "Chemotherapy infusion", "injection", ["chemo"], ("latex",), ["anticoagulant"], ["ckd", "heart", "pregnancy"], ["hb", "platelets", "creatinine"], False, "low"),
    _p("PROC-EPI-DECOMP", "Nerve block", "anaesthesia", ["peripheral nerve block"], ("local_anaesthetic", "chlorhexidine", "latex"), ["anticoagulant", "antiplatelet"], ["bleeding", "heart", "epilepsy"], ["platelets"], True, "moderate"),
    _p("PROC-ECT", "Electroconvulsive therapy", "anaesthesia", ["ect"], ("general_anaesthetic",), [], ["heart", "epilepsy", "pregnancy"], [], False, "low", True),
    _p("PROC-TUBE", "Chest tube insertion", "surgery", ["intercostal drain"], ("latex", "local_anaesthetic", "chlorhexidine"), ["anticoagulant", "antiplatelet"], ["bleeding"], ["platelets", "inr"], True, "moderate"),
]
BY_ID = {p["id"]: p for p in PROCEDURES}


def search(q: str, limit: int = 12) -> list[dict]:
    q = (q or "").lower().strip()
    out = []
    for p in PROCEDURES:
        hay = [p["name"].lower()] + [a.lower() for a in p["aliases"]]
        score = 0 if any(h.startswith(q) for h in hay) else 1 if any(q in h for h in hay) else None
        if q == "" or score is not None:
            out.append((score or 0, p))
    out.sort(key=lambda t: (t[0], t[1]["name"]))
    return [p for _, p in out[:limit]]


def match(text: str) -> dict | None:
    """Free text to a catalogue entry. Exact name or alias only, so a guess never becomes a verdict."""
    t = (text or "").lower().strip()
    for p in PROCEDURES:
        if t == p["name"].lower() or t in [a.lower() for a in p["aliases"]]:
            return p
    return None


# Spoken words that mean a catalogue procedure, beyond its name and aliases. Added in spec 0027 so the consult agent can tell
# which procedures the system knows. A word listed here is only ever matched to ONE procedure, never guessed.
SYNONYMS = {
    "PROC-SUTURE": ["suturing", "suture", "sutures", "stitching", "stitch", "stitching up", "wound closure", "closing the wound"],
    "PROC-XRAY": ["x ray", "xray", "x rays", "chest x ray"],
    "PROC-IND": ["drain the abscess", "draining the abscess", "incision and drainage"],
    "PROC-CAST": ["plaster", "plaster cast", "cast", "splint"],
    "PROC-VACCINE": ["vaccination", "vaccinate", "immunization", "tetanus shot", "tt injection"],
    "PROC-IM-INJ": ["intramuscular injection", "im shot"],
    "PROC-IV-ABX": ["intravenous antibiotic", "iv antibiotics"],
    "PROC-DENT-EXT": ["extract the tooth", "tooth pulled", "extraction"],
    "PROC-DENT-RCT": ["root canal"],
    "PROC-ENDOSCOPY": ["endoscopy", "upper endoscopy", "gastroscopy"],
    "PROC-COLONO": ["colonoscopy"],
    "PROC-BIOPSY": ["biopsies"],
    "PROC-CHOLECYS": ["gallbladder surgery", "cholecystectomy"],
    "PROC-APPEND": ["appendicectomy", "appendix surgery"],
    "PROC-KNEE-REPL": ["knee replacement surgery", "total knee replacement"],
    "PROC-HIP-REPL": ["hip replacement surgery"],
    "PROC-CT-CONTRAST": ["ct scan with contrast", "contrast scan"],
    "PROC-LA": ["local anaesthetic", "local anesthetic", "numbing injection"],
    "PROC-BLOODTX": ["blood transfusion"],
    "PROC-CATARACT": ["cataract surgery"],
    "PROC-CSECTION": ["caesarean", "caesarean section"],
}
for _pid, _words in SYNONYMS.items():
    _e = BY_ID[_pid]
    _e["aliases"] = list(dict.fromkeys(_e["aliases"] + _words))

_NEG = re.compile(r"\b(no need|not need|don'?t need|do not need|doesn'?t need|without|no |not |cancel|avoid|did not|didn'?t|never)\b", re.I)


def find_in_text(text: str) -> list[tuple[dict, str]]:
    """Procedures spoken in a sentence: [(catalogue entry, the words that matched)]. Whole words only, negated mentions
    ("no need for stitches") are skipped, and an alias that two procedures share is skipped rather than guessed."""
    t = " " + re.sub(r"[-_/]", " ", (text or "").lower()) + " "
    if _NEG.search(t):
        return []
    hits: list[tuple[int, dict, str]] = []
    claimed: dict[str, int] = {}
    for p in PROCEDURES:
        for w in {p["name"].lower(), *[a.lower() for a in p["aliases"]]}:
            claimed[w] = claimed.get(w, 0) + 1
    for p in PROCEDURES:
        for w in sorted({p["name"].lower(), *[a.lower() for a in p["aliases"]]}, key=len, reverse=True):
            if claimed[w] > 1 or len(w) < 3:
                continue
            m = re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", t)
            if m:
                hits.append((m.start(), p, w))
                break
    hits.sort(key=lambda h: h[0])
    return [(p, w) for _, p, w in hits]
