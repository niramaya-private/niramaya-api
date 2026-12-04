"""Imported Indian drug knowledge: brand to ingredients, ingredient interactions, drug families for allergies.
All of it is public data that no clinician has reviewed. Callers must say so. The curated catalog stays the only
source for dose limits and condition rules."""
import re
from collections import Counter

from sqlalchemy import and_, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import DrugBrand, DrugPair

FORMS = {"tablet", "tablets", "tab", "capsule", "capsules", "cap", "syrup", "syp", "injection", "inj", "cream", "gel", "drops", "drop", "suspension", "susp",
         "ointment", "oral", "solution", "lotion", "powder", "sachet", "spray", "inhaler", "infusion", "respules", "kit", "shampoo", "soap", "oil", "granules",
         "liquid", "mouthwash", "gargle", "rotacaps", "dt", "mg", "mcg", "ml", "gm", "iu", "tablets.", "strip", "bottle", "vial", "ampoule", "expectorant", "emulsion"}
SALT_SUFFIX = {"hydrochloride", "hcl", "maleate", "sodium", "potassium", "besylate", "succinate", "tartrate", "mesylate", "sulfate", "sulphate", "phosphate", "acetate",
               "citrate", "fumarate", "bromide", "chloride", "nitrate", "dihydrate", "monohydrate", "anhydrous", "proxetil", "axetil", "medoxomil", "pivoxil", "trihydrate",
               "hemihydrate", "hydrobromide", "valerate", "propionate", "dipropionate", "furoate", "lactate", "gluconate", "oxalate", "pamoate", "disodium", "cilexetil", "hyclate", "magnesium", "calcium"}
SYN = {"paracetamol": "acetaminophen", "adrenaline": "epinephrine", "noradrenaline": "norepinephrine", "frusemide": "furosemide", "amoxycillin": "amoxicillin",
       "thyroxine": "levothyroxine", "cotrimoxazole": "sulfamethoxazole", "acetylsalicylic acid": "aspirin", "salbutamol": "salbutamol", "vitamin d3": "cholecalciferol",
       "colecalciferol": "cholecalciferol", "ferrous sulfate": "iron", "ferrous": "iron", "sodium valproate": "valproic acid", "valproate": "valproic acid",
       "clavulanate": "clavulanic acid", "cefalexin": "cephalexin", "rifampin": "rifampicin", "glibenclamide": "glyburide", "pethidine": "meperidine",
       "ciclosporin": "cyclosporine", "lignocaine": "lidocaine", "mefenamic": "mefenamic acid", "isoprenaline": "isoproterenol", "benzathine penicillin": "penicillin g"}
CURATED_COMBOS = {"amoxicillin clavulanate": ["amoxicillin", "clavulanic acid"]}
_WORD = re.compile(r"[a-z][a-z0-9\-]*")


def ingredient_key(name: str) -> str:
    """'Chlorpheniramine Maleate (4mg)' becomes 'chlorpheniramine'. Indian names map to the international ones."""
    t = re.sub(r"\(.*?\)", " ", (name or "").lower())
    t = re.sub(r"\d+(\.\d+)?\s*(mg|mcg|g|ml|iu|%)?", " ", t)
    words = _WORD.findall(t)
    while len(words) > 1 and words[-1] in SALT_SUFFIX:
        words.pop()
    k = " ".join(words).strip()
    return SYN.get(k, SYN.get(words[0], k) if len(words) == 1 else k)


def curated_keys(generic: str) -> list[str]:
    return CURATED_COMBOS.get(generic) or [ingredient_key(generic)]


def brand_key(name: str) -> tuple[str, str]:
    """(key, first token) of a brand as written on a prescription or in the brand list: no forms, strengths or numbers."""
    t = re.sub(r"\(.*?\)", " ", (name or "").lower())
    words = [w for w in _WORD.findall(t) if w not in FORMS and not w.isdigit()]
    return " ".join(words), (words[0] if words else "")


# ---- drug families, for allergies ----
NSAIDS = {"ibuprofen", "diclofenac", "aceclofenac", "naproxen", "ketorolac", "nimesulide", "etoricoxib", "celecoxib", "mefenamic acid", "piroxicam", "indomethacin",
          "aspirin", "ketoprofen", "flurbiprofen", "lornoxicam", "meloxicam", "dexketoprofen", "etodolac", "parecoxib"}
MACROLIDES = {"azithromycin", "clarithromycin", "erythromycin", "roxithromycin"}


def family_of(key: str) -> str | None:
    if key.endswith("cillin") or key in ("penicillin g", "penicillin v", "benzylpenicillin"):
        return "penicillin"
    if key.startswith(("cef", "ceph")):
        return "cephalosporin"
    if key.endswith("penem"):
        return "carbapenem"
    if key.startswith("sulfa") or key in ("sulfamethoxazole", "sulfasalazine"):
        return "sulfonamide"
    if key in NSAIDS:
        return "nsaid"
    if key.endswith("floxacin"):
        return "fluoroquinolone"
    if key in MACROLIDES:
        return "macrolide"
    return None


ALLERGY_WORDS = {"penicillin": "penicillin", "pencillin": "penicillin", "amoxicillin": "penicillin", "cephalosporin": "cephalosporin", "sulfa": "sulfonamide", "sulpha": "sulfonamide",
                 "sulfonamide": "sulfonamide", "nsaid": "nsaid", "aspirin": "nsaid", "ibuprofen": "nsaid", "quinolone": "fluoroquinolone", "floxacin": "fluoroquinolone", "macrolide": "macrolide"}


def allergy_family(substance: str) -> str | None:
    s = (substance or "").lower()
    for w, fam in ALLERGY_WORDS.items():
        if w in s:
            return fam
    return family_of(ingredient_key(s))


# ---- resolving a medicine name ----
async def _best_composition(session: AsyncSession, rows: list) -> tuple[list[dict], float] | None:
    if not rows:
        return None
    comp = Counter(tuple(sorted(i["key"] for i in r)) for r in rows)
    top, n = comp.most_common(1)[0]
    chosen = next(r for r in rows if tuple(sorted(i["key"] for i in r)) == top)
    return chosen, n / len(rows)


async def resolve(session: AsyncSession, name: str) -> dict | None:
    """Brand or ingredient name to ingredients. None when nothing is known. 'via' says how sure we are:
    exact (this brand), family (same brand name, other strengths), ingredient (the name is itself an ingredient)."""
    raw = (name or "").strip()
    if not raw:
        return None
    parts = [p.strip() for p in re.split(r"\s*(?:\+|/| and )\s*", raw) if p.strip()]
    if len(parts) > 1:  # "amoxicillin + clavulanic acid" written as ingredients
        keys = [ingredient_key(p) for p in parts]
        flags = [await _is_ingredient(session, k) for k in keys]
        if all(flags):
            return {"via": "ingredient", "brand": None, "ingredients": [{"key": k, "name": k.title()} for k in keys], "agreement": 1.0}
    key, first = brand_key(raw)
    ik = ingredient_key(raw)
    if await _is_ingredient(session, ik) and ik == key.replace("-", " "):
        return {"via": "ingredient", "brand": None, "ingredients": [{"key": ik, "name": ik.title()}], "agreement": 1.0}
    if key:
        rows = (await session.scalars(select(DrugBrand.ingredients).where(DrugBrand.brand_key == key).limit(60))).all()
        got = await _best_composition(session, list(rows))
        if got:
            ing, agree = got
            b = await session.scalar(select(DrugBrand.brand).where(DrugBrand.brand_key == key).limit(1))
            return {"via": "exact", "brand": b, "ingredients": ing, "agreement": round(agree, 2)}
        if first:
            rows = (await session.scalars(select(DrugBrand.ingredients).where(DrugBrand.first_token == first).limit(300))).all()
            got = await _best_composition(session, list(rows))
            if got:
                ing, agree = got
                return {"via": "family", "brand": first.title(), "ingredients": ing, "agreement": round(agree, 2)}
    if await _is_ingredient(session, ik):
        return {"via": "ingredient", "brand": None, "ingredients": [{"key": ik, "name": ik.title()}], "agreement": 1.0}
    return None


_known: set[str] | None = None


async def _is_ingredient(session: AsyncSession, key: str) -> bool:
    global _known
    if _known is None:
        rows = (await session.execute(text("SELECT a_key FROM drug_pairs UNION SELECT b_key FROM drug_pairs UNION SELECT key FROM drug_ingredients"))).all()
        _known = {r[0] for r in rows}
    return key in _known


def reset_cache() -> None:
    global _known
    _known = None


async def pair_severities(session: AsyncSession, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """Imported interaction severity for ingredient key pairs (order does not matter)."""
    norm = {tuple(sorted(p)) for p in pairs if p[0] != p[1]}
    if not norm:
        return {}
    rows = (await session.scalars(select(DrugPair).where(tuple_(DrugPair.a_key, DrugPair.b_key).in_(list(norm))))).all()
    return {(r.a_key, r.b_key): {"severity": r.severity, "a": r.a_name, "b": r.b_name} for r in rows}
