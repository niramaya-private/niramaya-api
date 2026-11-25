"""Deterministic prescription safety checks. No model in the loop. See memory note dec-011-safety-engine.
The dataset is illustrative, not clinical grade, and every result says so."""
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.drugs.catalog import CONDITION_RULES, CROSS_ALLERGY, INTERACTIONS, Drug, find_drug, matches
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


@dataclass
class Alert:
    code: str
    severity: str
    drug: str
    message: str
    other: str | None = None
    requires_ack: bool = False
    blocks_signing: bool = False

    @property
    def key(self) -> str:
        return f"{self.code}|{self.drug}|{self.other or ''}"

    def as_dict(self) -> dict:
        return {"key": self.key, "code": self.code, "severity": self.severity, "drug": self.drug, "other": self.other,
                "message": self.message, "requires_ack": self.requires_ack, "blocks_signing": self.blocks_signing}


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

    for it, d in proposed:
        if d is None:
            alerts.append(_alert("UNKNOWN_DRUG", "warning", it.name, "This medicine is not in the safety catalog, so it was not checked.", ack=True))
        if not it.dose_text or not it.times:
            alerts.append(_alert("INCOMPLETE", "warning", it.name, "Dose and how often are needed before signing.", ack=False, block=True))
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

    classes = {d.cls for d in pool}
    if ({"acei", "arb"} & classes) and "nsaid" in classes and ({"thiazide", "loop_diuretic"} & classes) \
            and any(d.cls in ("nsaid", "acei", "arb", "thiazide", "loop_diuretic") for d in new):
        alerts.append(_alert("TRIPLE_WHAMMY", "critical", "nsaid", "ACE inhibitor or ARB, an NSAID and a diuretic together can cause sudden kidney failure.", "acei/arb+diuretic"))

    uniq = {a.key: a for a in alerts}
    ordered = sorted(uniq.values(), key=lambda a: (-RANK[a.severity], a.drug))
    return {"alerts": [a.as_dict() for a in ordered], "engine": engine,
            "checked": [d.generic for d in new], "active": [d.generic for d in active],
            "disclaimer": "Illustrative dataset for a prototype. Not clinical grade. A doctor decides."}
