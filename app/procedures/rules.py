"""Deterministic procedure rules. Pure: facts in, findings out. No model, no network. Never returns a safe verdict."""
from datetime import UTC, date, datetime

from app.procedures.catalogue import AGENT_LABEL, AGENTS, COND_LABEL, CONDITIONS, HOLD, HOLD_LABEL, LAB_LABEL, LAB_WORDS, RULESET

MAX_LAB_AGE_DAYS = 30
HOLD_IDS = {"anticoagulant": "PROC-HOLD-ACO", "antiplatelet": "PROC-HOLD-APL", "nsaid": "PROC-HOLD-NSA", "metformin": "PROC-HOLD-MET", "sglt2": "PROC-HOLD-SGL", "steroid": "PROC-HOLD-STE", "insulin": "PROC-HOLD-INS"}
SEV_ORDER = {"stop": 0, "check": 1, "info": 2, "not_checked": 3}


def _f(key, kind, sev, title, why, rule, sources=(), ask=False, extra=None):
    return {"key": key, "kind": kind, "severity": sev, "title": title, "why": why, "rule_id": rule, "rule_reviewed": False,
            "sources": list(sources), "ask_patient": ask, "requires_reason": sev == "stop", **(extra or {})}


def _has(text: str, words: list[str]) -> bool:
    t = (text or "").lower()
    return any(w in t for w in words)


def _lab(labs: list[dict], key: str) -> dict | None:
    rows = [lab for lab in labs if lab["status"] != "discarded" and _has(lab["analyte"], LAB_WORDS[key])]
    rows.sort(key=lambda r: r["measured_at"], reverse=True)
    return rows[0] if rows else None


def evaluate(proc: dict, facts: dict, today: date | None = None) -> dict:
    """proc: catalogue entry. facts: allergies, conditions, medications, labs, body_areas (recorded), planned_area, planned_side."""
    today = today or datetime.now(UTC).date()
    out, checked, unchecked = [], [], []
    pid = proc["id"]

    # allergies
    allergies = facts["allergies"]
    if not allergies:
        unchecked.append("Allergies: none recorded. That is not the same as no allergies.")
        out.append(_f("data.allergies", "DATA_MISSING", "not_checked", "No allergy information on file", "An empty list may mean nobody asked. Ask the patient before the procedure.", "PROC-DATA-001", ask=True))
    else:
        checked.append(f"Allergies ({len(allergies)})")
    for a in allergies:
        for agent in proc["uses"]:
            if _has(a["substance"], AGENTS[agent]):
                mild = (a.get("severity") or "") == "mild"
                out.append(_f(f"allergy.{agent}.{a['id']}", "ALLERGY_CONFLICT", "check" if mild else "stop",
                              f"{a['substance'].capitalize()} allergy recorded, procedure may involve {AGENT_LABEL[agent]}",
                              f"Rule PROC-ALG-001: {proc['name']} commonly involves {AGENT_LABEL[agent]}. Reaction on file: {a.get('reaction') or 'not recorded'}. Severity: {a.get('severity') or 'not recorded'}.",
                              "PROC-ALG-001", [{"type": "allergy", "id": a["id"], "label": a["substance"]}], ask=True, extra={"agent": agent}))

    # medicines
    meds = facts["medications"]
    if not meds:
        unchecked.append("Medicines: no active medicine list on file.")
        out.append(_f("data.medicines", "DATA_MISSING", "not_checked", "No medicine list on file", "Blood thinners and diabetes medicines change the plan. Ask what the patient takes.", "PROC-DATA-002", ask=True))
    else:
        checked.append(f"Medicines ({len(meds)})")
    for m in meds:
        name = f"{m.get('name') or ''} {m.get('generic_name') or ''}"
        for cls in proc["hold"]:
            if _has(name, HOLD[cls]):
                high_bleed = cls in ("anticoagulant", "antiplatelet") and proc["bleeding"] in ("high", "moderate") and (cls == "anticoagulant" or proc["bleeding"] == "high")
                sev = "stop" if cls == "anticoagulant" and high_bleed else "check"
                out.append(_f(f"hold.{cls}.{m['id']}", "HOLD_DRUG", sev,
                              f"{m['name']} {m.get('dose_text') or ''}: {HOLD_LABEL[cls]} to review before {proc['name'].lower()}".replace("  ", " "),
                              f"Rule {HOLD_IDS[cls]}: {HOLD_LABEL[cls]} affects this procedure (bleeding risk {proc['bleeding']}). A written plan for the dose is needed.",
                              HOLD_IDS[cls], [{"type": "medication", "id": m["id"], "label": m["name"]}], ask=True, extra={"drug_class": cls}))

    # conditions
    conds = [c for c in facts["conditions"] if c.get("status", "active") == "active"]
    checked.append(f"Conditions ({len(conds)})")
    for c in conds:
        for cond in proc["conditions"]:
            if _has(c["name"], CONDITIONS[cond]):
                stop = cond == "pregnancy" and "iodine" in proc["uses"]
                out.append(_f(f"cond.{cond}.{c['id']}", "CONDITION_RISK", "stop" if stop else "check",
                              f"{c['name'].capitalize()}: {COND_LABEL[cond]} matters for {proc['name'].lower()}",
                              f"Rule PROC-COND-{cond[:4].upper()}: {COND_LABEL[cond]} raises the risk for this procedure. Review before going ahead.",
                              f"PROC-COND-{cond[:4].upper()}", [{"type": "condition", "id": c["id"], "label": c["name"]}], ask=True, extra={"condition": cond}))

    # labs
    labs = facts["labs"]
    for key in proc["labs"]:
        row = _lab(labs, key)
        if row is None:
            unchecked.append(f"{LAB_LABEL[key]}: no value on file")
            out.append(_f(f"lab.missing.{key}", "LAB_MISSING", "not_checked", f"{LAB_LABEL[key]}: no value on file", f"Rule PROC-LAB-001: {proc['name']} needs a recent {LAB_LABEL[key].lower()}.", "PROC-LAB-001"))
            continue
        age = (today - row["measured_at"].date()).days
        src = [{"type": "lab", "id": row["id"], "label": f"{row['analyte']} {row['value']:g} {row.get('unit') or ''}".strip()}]
        if row["status"] == "draft":
            unchecked.append(f"{LAB_LABEL[key]}: value is an unconfirmed draft")
            out.append(_f(f"lab.draft.{key}", "LAB_MISSING", "not_checked", f"{LAB_LABEL[key]}: value is a draft, not confirmed", "A machine read value is not used until a clinician confirms it.", "PROC-LAB-002", src))
            continue
        if age > MAX_LAB_AGE_DAYS:
            unchecked.append(f"{LAB_LABEL[key]}: last value is {age} days old")
            out.append(_f(f"lab.stale.{key}", "LAB_STALE", "not_checked", f"{LAB_LABEL[key]}: last value is {age} days old", f"Rule PROC-LAB-003: values older than {MAX_LAB_AGE_DAYS} days are not used. Repeat it.", "PROC-LAB-003", src))
            continue
        checked.append(f"{LAB_LABEL[key]} ({age} d old)")
        v = row["value"]
        severe = (key == "egfr" and v < 30 and "iodine" in proc["uses"]) or (key == "inr" and v > 1.5 and proc["bleeding"] == "high") or (key == "platelets" and v < 50 and proc["bleeding"] != "low")
        if row["flag"] in ("low", "high") or severe:
            out.append(_f(f"lab.flag.{key}", "LAB_OUT_OF_RANGE", "stop" if severe else "check", f"{LAB_LABEL[key]} is {row['flag'] if row['flag'] != 'normal' else 'out of range'}: {v:g} {row.get('unit') or ''}".strip(),
                          f"Rule PROC-LAB-004: out of range before {proc['name'].lower()}.", "PROC-LAB-004", src))

    # site
    areas, side, planned_area = facts.get("body_areas", []), facts.get("planned_side"), facts.get("planned_area")
    if proc["laterality"]:
        if not side:
            out.append(_f("site.unclear", "SITE_UNCLEAR", "stop", "Side of the procedure is not recorded", f"Rule PROC-SITE-001: {proc['name']} needs a side (left, right or both) on the plan.", "PROC-SITE-001", ask=True))
        else:
            checked.append("Side of procedure")
            for b in areas:
                if b["status"] == "unwell" and b.get("side") in ("left", "right") and side in ("left", "right") and b["side"] != side and (planned_area is None or b["area"] == planned_area):
                    out.append(_f(f"site.mismatch.{b['id']}", "SITE_UNCLEAR", "stop", f"Planned side is {side}, {b['side']} {b['area']} is recorded unwell",
                                  "Rule PROC-SITE-002: the planned side differs from the side recorded unwell. Confirm with the patient.", "PROC-SITE-002", [{"type": "body_area", "id": b["id"], "label": f"{b['side']} {b['area']}"}], ask=True))
    for b in areas:
        if b["status"] == "operated" and (planned_area is None or b["area"] == planned_area):
            out.append(_f(f"site.prior.{b['id']}", "PRIOR_SURGERY_SITE", "info", f"Earlier operation recorded: {b.get('side') or ''} {b['area']}".replace("  ", " "), "Rule PROC-SITE-003: scarring or an implant may be present.", "PROC-SITE-003", [{"type": "body_area", "id": b["id"], "label": b["area"]}]))
    if not planned_area:
        unchecked.append("Body area: not set on the plan")

    out.sort(key=lambda f: (SEV_ORDER[f["severity"]], f["key"]))
    n = lambda s: sum(1 for f in out if f["severity"] == s)  # noqa: E731
    summary = "stop" if n("stop") else "check" if n("check") else "nothing_found"
    return {"findings": out, "summary": summary, "counts": {s: n(s) for s in SEV_ORDER},
            "coverage": {"checked": checked, "not_checked": unchecked, "ruleset": RULESET,
                         "statement": "Nothing here means safe. It means nothing was found in the data we have." if summary == "nothing_found" else None}}
