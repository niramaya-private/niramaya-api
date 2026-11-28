"""Deterministic prescription safety checks. No model in the loop. See memory note dec-011-safety-engine.
The dataset is illustrative, not clinical grade, and every result says so."""
import re
from dataclasses import dataclass, field, replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.drugs.catalog import CONDITION_RULES, CROSS_ALLERGY, INTERACTIONS, Drug, find_drug, matches
from app.drugs import knowledge
from app.models import Allergy, Condition, LabResult, Medication
from app.safety import graph as cat_graph

RANK = {"info": 0, "warning": 1, "critical": 2}
NO_DUP_CLASSES = {"vitamin", "iron", "calcium", "analgesic", "nsaid"}  # nsaid pairs are covered by the interaction table
DOSE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|mcg|g)\b", re.I)


@dataclass
class Item:
    name: str
    generic: str | None
    dose_text: str | None
    times: list[str]
    action: str = "start"
    prn: bool = False   # as needed: no fixed times, so "how often" is answered


@dataclass
class Alert:
    code: str
    severity: str
    drug: str
    message: str
    other: str | None = None
    requires_ack: bool = False
    blocks_signing: bool = False
    also: tuple = ()  # the other sources (e.g. the kidney and the ckd trigger) that raised this same message

    @property
    def key(self) -> str:
        return f"{self.code}|{self.drug}|{self.other or ''}"

    def as_dict(self) -> dict:
        return {"key": self.key, "code": self.code, "severity": self.severity, "drug": self.drug, "other": self.other,
                "message": self.message, "requires_ack": self.requires_ack, "blocks_signing": self.blocks_signing,
                "sources": [s for s in (self.other, *self.also) if s], "alias_keys": [f"{self.code}|{self.drug}|{s}" for s in self.also]}


def dose_mg(text: str | None) -> float | None:
    m = DOSE.search(text or "")
    if not m:
        return None
    v, u = float(m.group(1)), m.group(2).lower()
    return v / 1000 if u == "mcg" else v * 1000 if u == "g" else v


def _alert(code, sev, drug, msg, other=None, ack=None, block=False) -> Alert:
    return Alert(code, sev, drug, msg, other, requires_ack=(sev == "critical") if ack is None else ack, blocks_signing=block)


def _allergy_hits(substance: str, d: Drug) -> str | None:
    """'direct' when the allergy names this drug, its brand, or its allergy group (e.g. penicillin, NSAID)."""
    s = substance.strip().lower()
    names = {d.generic, *d.aliases} | ({d.group} if d.group else set())
    if s in names or any(n and (n in s or s in n) and len(s) >= 4 for n in names):
        return "direct"
    return None


async def context(session: AsyncSession, patient_id) -> dict:
    allergies = (await session.scalars(select(Allergy).where(Allergy.patient_id == patient_id, Allergy.deleted_at.is_(None)))).all()
    conds = (await session.scalars(select(Condition).where(Condition.patient_id == patient_id, Condition.deleted_at.is_(None),
                                                           Condition.status == "active"))).all()
    meds = (await session.scalars(select(Medication).where(Medication.patient_id == patient_id, Medication.deleted_at.is_(None),
                                                           Medication.status == "active"))).all()
    cr = await session.scalar(select(LabResult).where(LabResult.patient_id == patient_id, LabResult.status == "confirmed",
                                                      LabResult.analyte.ilike("%creatinine%")).order_by(LabResult.created_at.desc()))
    return {"allergies": [a.substance for a in allergies], "conditions": [c.name.lower() for c in conds],
            "active": [(m.generic_name or m.name) for m in meds], "creatinine": cr.value if cr else None}


async def check(session: AsyncSession, patient_id, items: list[Item]) -> dict:
    ctx = await context(session, patient_id)
    alerts: list[Alert] = []
    proposed = [(it, find_drug(it.generic or it.name)) for it in items if it.action == "start"]
    stopping = {(find_drug(it.generic or it.name) or Drug(it.name.lower(), "", None, (), None, "")).generic
                for it in items if it.action == "stop"}
    active = [d for d in (find_drug(n) for n in ctx["active"]) if d and d.generic not in stopping]
    new = [d for _, d in proposed if d]

    resolved: dict[str, dict] = {}   # medicines outside the curated catalog that the brand list could name
    coverage: list[dict] = []
    for it, d in proposed:
        if d is None:
            r = await knowledge.resolve(session, it.name)
            if r:
                resolved[it.name] = r
                names = " + ".join(i["name"] for i in r["ingredients"])
                how = {"exact": "this brand", "family": "this brand name (other strengths)", "ingredient": "its ingredient name"}[r["via"]]
                alerts.append(_alert("UNREVIEWED_DRUG", "warning", it.name, f"Not in the curated safety catalog. Matched by {how} to {names} from a public Indian brand list that no clinician has reviewed. "
                                     "Interactions and allergy families were checked. Dose limits and condition rules were NOT checked."
                                     + (" Products with this name contain different ingredients, so confirm what the patient is given." if r["agreement"] < 0.6 else ""), ack=False))
                coverage.append({"drug": it.name, "level": "partial", "via": r["via"], "ingredients": [i["name"] for i in r["ingredients"]], "agreement": r["agreement"]})
            else:
                alerts.append(_alert("UNKNOWN_DRUG", "warning", it.name, "This medicine is not in the safety catalog and the brand list does not know it, so it was NOT checked.", ack=True))
                coverage.append({"drug": it.name, "level": "none", "via": None, "ingredients": []})
        else:
            coverage.append({"drug": it.name, "level": "full", "via": "catalog", "ingredients": [d.generic]})
        gaps = [w for w, ok in (("dose", bool((it.dose_text or "").strip())), ("how often", bool(it.times) or it.prn)) if not ok]
        if gaps:
            alerts.append(_alert("INCOMPLETE", "warning", it.name, f"{it.name}: {' and '.join(gaps)} {'is' if len(gaps) == 1 else 'are'} missing.", ack=False, block=True))
    for it, d in proposed:
        if d is None:
            continue
        for sub in ctx["allergies"]:
            if _allergy_hits(sub, d):
                alerts.append(_alert("ALLERGY", "critical", d.generic, f"The patient is allergic to {sub}.", sub))
            else:
                for grp, cross in CROSS_ALLERGY.items():
                    if d.group in cross and _allergy_hits(sub, Drug(grp, "", grp, (grp,), None, "")):
                        sev, msg = cross[d.group]
                        alerts.append(_alert("CROSS_ALLERGY", sev, d.generic, msg, sub))
        mg, per = dose_mg(it.dose_text), len(it.times)
        if mg and per and d.max_daily_mg:
            daily = mg * per
            if daily > d.max_daily_mg * 1.5:
                alerts.append(_alert("DOSE_HIGH", "critical", d.generic, f"{daily:g} mg a day is far above the usual limit of {d.max_daily_mg:g} mg."))
            elif daily > d.max_daily_mg:
                alerts.append(_alert("DOSE_HIGH", "warning", d.generic, f"{daily:g} mg a day is above the usual limit of {d.max_daily_mg:g} mg."))
        for kw, cls, sev, msg in CONDITION_RULES:
            if d.cls == cls and any(kw in c for c in ctx["conditions"]):
                alerts.append(_alert("CONDITION_RISK", sev, d.generic, msg, kw))
        if ctx["creatinine"] is not None:
            if d.generic == "metformin" and ctx["creatinine"] > 1.5:
                alerts.append(_alert("KIDNEY_RISK", "critical", d.generic, f"Creatinine is {ctx['creatinine']:g} mg/dL. Metformin may be unsafe.", "creatinine"))
            if d.cls == "nsaid" and ctx["creatinine"] > 1.3:
                alerts.append(_alert("KIDNEY_RISK", "warning", d.generic, f"Creatinine is {ctx['creatinine']:g} mg/dL. NSAIDs can harm the kidneys.", "creatinine"))
        for other in active:
            if other.generic == d.generic:
                alerts.append(_alert("DUPLICATE_DRUG", "warning", d.generic, "The patient already takes this medicine."))
            elif d.cls == other.cls and d.cls not in NO_DUP_CLASSES:
                alerts.append(_alert("DUPLICATE_CLASS", "warning", d.generic, f"Same type of medicine as {other.generic} ({d.cls.replace('_', ' ')}).", other.generic))
    for i, a in enumerate(new):  # two new medicines of the same type
        for b in new[i + 1:]:
            if a.cls == b.cls and a.cls not in NO_DUP_CLASSES:
                alerts.append(_alert("DUPLICATE_CLASS", "warning", a.generic, f"Same type of medicine as {b.generic} in this prescription.", b.generic))

    # interactions: every pair that involves at least one new medicine
    pool = list({d.generic: d for d in active + new}.values())
    pairs = [(a.generic, b.generic) for i, a in enumerate(pool) for b in pool[i + 1:] if a in new or b in new]
    found = await cat_graph.interactions_for(pairs)
    engine = "graph"
    if found is None:
        engine, found = "python", []
        for a, b in pairs:
            da, db = find_drug(a), find_drug(b)
            for ra, rb, sev, effect in INTERACTIONS:
                if (matches(da, ra) and matches(db, rb)) or (matches(da, rb) and matches(db, ra)):
                    found.append({"a": a, "b": b, "severity": sev, "effect": effect})
                    break
    for f in found:
        alerts.append(_alert("INTERACTION", f["severity"], f["a"], f["effect"], f["b"]))

    imported_used = False
    if resolved or new:
        ext, imported_used = await _imported_checks(session, ctx, proposed, resolved, active, new, stopping, found)
        alerts.extend(ext)

    classes = {d.cls for d in pool}
    if ({"acei", "arb"} & classes) and "nsaid" in classes and ({"thiazide", "loop_diuretic"} & classes) \
            and any(d.cls in ("nsaid", "acei", "arb", "thiazide", "loop_diuretic") for d in new):
        alerts.append(_alert("TRIPLE_WHAMMY", "critical", "nsaid", "ACE inhibitor or ARB, an NSAID and a diuretic together can cause sudden kidney failure.", "acei/arb+diuretic"))

    uniq = {a.key: a for a in alerts}
    same: dict[tuple, Alert] = {}
    for a in sorted(uniq.values(), key=lambda a: a.key):  # one pill per message: "ckd" and "kidney" both say the same sentence
        first = same.get((a.code, a.drug, a.severity, a.message))
        if first is None:
            same[(a.code, a.drug, a.severity, a.message)] = a
        else:
            same[(a.code, a.drug, a.severity, a.message)] = replace(first, also=(*first.also, a.other or ""))
    ordered = sorted(same.values(), key=lambda a: (-RANK[a.severity], a.drug))
    return {"alerts": [a.as_dict() for a in ordered], "engine": engine,
            "checked": [d.generic for d in new], "active": [d.generic for d in active], "coverage": coverage,
            "sources": ([{"name": "DDInter 2.0", "licence": "CC BY-NC-SA 4.0, non-commercial", "status": "public data, not reviewed", "url": "https://ddinter2.scbdd.com"}] if imported_used else []),
            "disclaimer": "Illustrative dataset for a prototype. Not clinical grade. A doctor decides."}


SEV_MAP = {"major": ("critical", True), "moderate": ("warning", False), "minor": ("info", False)}


async def _imported_checks(session, ctx, proposed, resolved, active, new, stopping, curated_found):
    """Interactions from the imported public table and allergy families for medicines outside the curated catalog.
    Everything here is flagged as unreviewed. Returns (alerts, whether the imported data answered anything)."""
    out: list[Alert] = []
    new_items: list[tuple[str, set[str]]] = [(d.generic, set(knowledge.curated_keys(d.generic))) for d in new]
    for it, d in proposed:
        if d is None and it.name in resolved:
            new_items.append((it.name, {i["key"] for i in resolved[it.name]["ingredients"]}))
    active_items: list[tuple[str, set[str]]] = []
    for name in ctx["active"]:
        d = find_drug(name)
        if d is not None:
            if d.generic not in stopping:
                active_items.append((d.generic, set(knowledge.curated_keys(d.generic))))
        else:
            r = await knowledge.resolve(session, name)
            if r:
                active_items.append((name, {i["key"] for i in r["ingredients"]}))
    done = {frozenset((f["a"], f["b"])) for f in curated_found}
    pairs: dict[tuple[str, str], tuple[str, str]] = {}
    for i, (an, ak) in enumerate(new_items):
        for bn, bk in new_items[i + 1:] + active_items:
            if an == bn or frozenset((an, bn)) in done:
                continue
            for x in ak:
                for y in bk:
                    if x != y:
                        pairs[tuple(sorted((x, y)))] = (an, bn)
    hits = await knowledge.pair_severities(session, set(pairs))
    for key, (an, bn) in pairs.items():
        h = hits.get(key)
        if h and h["severity"] in SEV_MAP:
            sev, ack = SEV_MAP[h["severity"]]
            out.append(_alert("IMPORTED_INTERACTION", sev, an, f"{h['a']} and {h['b']}: listed as a {h['severity']} interaction in DDInter 2.0, a public database that no clinician here has reviewed. "
                              "Check a trusted reference before prescribing.", bn, ack=ack))
    for it, d in proposed:
        r = resolved.get(it.name) if d is None else None
        if not r:
            continue
        for ing in r["ingredients"]:
            fam = knowledge.family_of(ing["key"])
            for sub in ctx["allergies"]:
                af = knowledge.allergy_family(sub)
                if sub.strip().lower() == ing["key"] or (af and af == fam):
                    out.append(_alert("ALLERGY", "critical", it.name, f"The patient is allergic to {sub}. {it.name} contains {ing['name']}, a {fam or 'matching'} medicine. Matched from an unreviewed brand list.", sub))
                elif af == "penicillin" and fam == "cephalosporin":
                    out.append(_alert("CROSS_ALLERGY", "warning", it.name, f"The patient is allergic to {sub}. {ing['name']} is a cephalosporin, which rarely reacts with penicillin allergy. Matched from an unreviewed brand list.", sub))
    return out, bool(hits)
