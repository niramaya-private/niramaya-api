"""Illustrative drug dataset for the capstone. NOT clinical grade: a small, readable table so the safety engine and the
medicine recogniser are deterministic. Brand names are common Indian brands. Always shown with that caveat."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Drug:
    generic: str
    cls: str                   # therapeutic class, used for duplicate therapy and class interactions
    group: str | None          # allergy group, for example penicillin or nsaid
    aliases: tuple[str, ...]   # brand names and spellings
    max_daily_mg: float | None
    typical: str


def _d(generic, cls, group, aliases, max_mg, typical):
    return Drug(generic, cls, group, tuple(a.lower() for a in aliases), max_mg, typical)


DRUGS: list[Drug] = [
    _d("metformin", "biguanide", None, ["glycomet", "glucophage", "obimet"], 2550, "500 mg twice daily"),
    _d("glimepiride", "sulfonylurea", "sulfonylurea", ["amaryl", "glimestar"], 8, "1 mg once daily"),
    _d("gliclazide", "sulfonylurea", "sulfonylurea", ["diamicron", "glizid"], 320, "80 mg once daily"),
    _d("sitagliptin", "dpp4", None, ["januvia", "zita"], 100, "100 mg once daily"),
    _d("insulin glargine", "insulin", None, ["lantus", "basalog"], None, "as directed"),
    _d("amlodipine", "ccb", None, ["amlokind", "norvasc", "amlong", "stamlo"], 10, "5 mg once daily"),
    _d("telmisartan", "arb", None, ["telma", "micardis"], 80, "40 mg once daily"),
    _d("losartan", "arb", None, ["losar", "cozaar", "repace"], 100, "50 mg once daily"),
    _d("ramipril", "acei", None, ["cardace", "ramace"], 10, "5 mg once daily"),
    _d("enalapril", "acei", None, ["envas", "vasotec"], 40, "5 mg twice daily"),
    _d("atenolol", "beta_blocker", None, ["tenormin", "aten"], 100, "50 mg once daily"),
    _d("metoprolol", "beta_blocker", None, ["metolar", "betaloc", "lopressor"], 200, "50 mg twice daily"),
    _d("hydrochlorothiazide", "thiazide", "sulfonamide", ["aquazide", "hctz"], 50, "12.5 mg once daily"),
    _d("furosemide", "loop_diuretic", "sulfonamide", ["lasix"], 600, "40 mg once daily"),
    _d("spironolactone", "k_sparing", None, ["aldactone", "lasilactone"], 200, "25 mg once daily"),
    _d("potassium chloride", "potassium", None, ["kcl", "slow-k"], 6000, "as directed"),
    _d("atorvastatin", "statin", None, ["atorva", "lipitor", "storvas"], 80, "10 mg at night"),
    _d("rosuvastatin", "statin", None, ["rosuvas", "crestor", "rosulip"], 40, "10 mg at night"),
    _d("aspirin", "nsaid", "nsaid", ["ecosprin", "disprin", "loprin"], 4000, "75 mg once daily"),
    _d("clopidogrel", "antiplatelet", None, ["plavix", "clopilet", "deplatt"], 75, "75 mg once daily"),
    _d("warfarin", "anticoagulant", None, ["warf", "coumadin", "uniwarfin"], 15, "as per INR"),
    _d("paracetamol", "analgesic", None, ["dolo", "crocin", "calpol", "acetaminophen", "pcm"], 4000, "500 mg three times daily"),
    _d("ibuprofen", "nsaid", "nsaid", ["brufen", "combiflam", "ibugesic"], 2400, "400 mg three times daily"),
    _d("diclofenac", "nsaid", "nsaid", ["voveran", "voltaren", "dynapar"], 150, "50 mg twice daily"),
    _d("naproxen", "nsaid", "nsaid", ["naprosyn", "xenobid"], 1250, "250 mg twice daily"),
    _d("ketorolac", "nsaid", "nsaid", ["ketorol", "toradol"], 40, "10 mg three times daily"),
    _d("nimesulide", "nsaid", "nsaid", ["nise", "nimulid"], 200, "100 mg twice daily"),
    _d("tramadol", "opioid", None, ["ultram", "tramazac"], 400, "50 mg twice daily"),
    _d("amoxicillin", "penicillin", "penicillin", ["mox", "novamox", "amoxil"], 3000, "500 mg three times daily"),
    _d("amoxicillin clavulanate", "penicillin", "penicillin", ["augmentin", "clavam", "moxclav", "amoxyclav"], 3000, "625 mg twice daily"),
    _d("cefixime", "cephalosporin", "cephalosporin", ["taxim-o", "zifi", "cefix"], 400, "200 mg twice daily"),
    _d("azithromycin", "macrolide", None, ["azithral", "zithromax", "azee"], 500, "500 mg once daily"),
    _d("clarithromycin", "macrolide", None, ["claribid", "biaxin"], 1000, "500 mg twice daily"),
    _d("ciprofloxacin", "fluoroquinolone", None, ["ciplox", "cifran", "cipro"], 1500, "500 mg twice daily"),
    _d("doxycycline", "tetracycline", None, ["doxy", "vibramycin"], 200, "100 mg twice daily"),
    _d("metronidazole", "nitroimidazole", None, ["flagyl", "metrogyl"], 2000, "400 mg three times daily"),
    _d("fluconazole", "azole", None, ["forcan", "zocon", "diflucan"], 400, "150 mg once"),
    _d("pantoprazole", "ppi", None, ["pan", "pantocid", "pantop"], 80, "40 mg before breakfast"),
    _d("omeprazole", "ppi", None, ["omez", "prilosec"], 40, "20 mg before breakfast"),
    _d("ondansetron", "antiemetic", None, ["emeset", "zofran", "ondem"], 32, "4 mg when needed"),
    _d("domperidone", "antiemetic", None, ["domstal", "motilium"], 30, "10 mg three times daily"),
    _d("cetirizine", "antihistamine", None, ["cetzine", "zyrtec", "alerid"], 10, "10 mg at night"),
    _d("levocetirizine", "antihistamine", None, ["levocet", "xyzal", "vozet"], 5, "5 mg at night"),
    _d("montelukast", "leukotriene", None, ["montair", "singulair"], 10, "10 mg at night"),
    _d("salbutamol", "bronchodilator", None, ["asthalin", "ventolin", "albuterol"], 32, "2 puffs when needed"),
    _d("levothyroxine", "thyroid", None, ["thyronorm", "eltroxin", "thyrox"], 0.3, "50 mcg before breakfast"),
    _d("prednisolone", "steroid", None, ["wysolone", "omnacortil", "deltasone"], 80, "10 mg once daily"),
    _d("sertraline", "ssri", None, ["serta", "zoloft", "daxid"], 200, "50 mg once daily"),
    _d("ferrous sulfate", "iron", None, ["fefol", "dexorange", "iron tablet"], 200, "200 mg once daily"),
    _d("calcium carbonate", "calcium", None, ["shelcal", "calcimax", "calcium tablet"], 2500, "500 mg twice daily"),
    _d("folic acid", "vitamin", None, ["folvite", "folic"], 5, "5 mg once daily"),
    _d("vitamin d3", "vitamin", None, ["cholecalciferol", "calcirol", "d-rise", "uprise-d3"], 0.05, "60000 IU weekly"),
]

# (a, b, severity, effect). a and b are generic names or "class:<cls>".
INTERACTIONS: list[tuple[str, str, str, str]] = [
    ("warfarin", "aspirin", "critical", "Much higher risk of serious bleeding."),
    ("warfarin", "class:nsaid", "critical", "NSAIDs raise bleeding risk with warfarin."),
    ("warfarin", "metronidazole", "critical", "Metronidazole strongly increases the effect of warfarin."),
    ("warfarin", "ciprofloxacin", "warning", "Can raise INR. Monitor closely."),
    ("warfarin", "fluconazole", "critical", "Fluconazole strongly increases the effect of warfarin."),
    ("warfarin", "clarithromycin", "warning", "Can raise INR. Monitor closely."),
    ("clopidogrel", "omeprazole", "warning", "Omeprazole can reduce the effect of clopidogrel. Prefer pantoprazole."),
    ("clopidogrel", "aspirin", "warning", "Dual antiplatelet therapy raises bleeding risk. Confirm it is intended."),
    ("class:acei", "spironolactone", "critical", "Risk of dangerously high potassium."),
    ("class:arb", "spironolactone", "critical", "Risk of dangerously high potassium."),
    ("class:acei", "potassium chloride", "critical", "Risk of dangerously high potassium."),
    ("class:arb", "potassium chloride", "critical", "Risk of dangerously high potassium."),
    ("class:acei", "class:nsaid", "warning", "NSAIDs can blunt blood pressure control and harm kidneys."),
    ("class:arb", "class:nsaid", "warning", "NSAIDs can blunt blood pressure control and harm kidneys."),
    ("atorvastatin", "clarithromycin", "critical", "Raises statin levels, risk of muscle damage."),
    ("rosuvastatin", "clarithromycin", "warning", "Raises statin levels. Consider pausing the statin."),
    ("sertraline", "tramadol", "critical", "Risk of serotonin syndrome and seizures."),
    ("class:sulfonylurea", "ciprofloxacin", "warning", "Can cause low blood sugar."),
    ("metformin", "ciprofloxacin", "warning", "Blood sugar may swing. Monitor."),
    ("levothyroxine", "calcium carbonate", "warning", "Calcium blocks absorption. Take 4 hours apart."),
    ("levothyroxine", "ferrous sulfate", "warning", "Iron blocks absorption. Take 4 hours apart."),
    ("ciprofloxacin", "calcium carbonate", "warning", "Calcium reduces absorption. Take 2 hours apart."),
    ("ciprofloxacin", "ferrous sulfate", "warning", "Iron reduces absorption. Take 2 hours apart."),
    ("doxycycline", "calcium carbonate", "warning", "Calcium reduces absorption. Take 2 hours apart."),
    ("doxycycline", "ferrous sulfate", "warning", "Iron reduces absorption. Take 2 hours apart."),
    ("class:beta_blocker", "insulin glargine", "info", "Beta blockers can hide the signs of low blood sugar."),
    ("class:statin", "fluconazole", "warning", "Raises statin levels. Watch for muscle pain."),
    ("class:nsaid", "prednisolone", "warning", "Together they raise the risk of stomach bleeding."),
    ("class:nsaid", "class:nsaid", "warning", "Two NSAIDs together add risk without more relief."),
]

# Conditions where a drug class needs a second look: (condition keyword, class, severity, message)
CONDITION_RULES: list[tuple[str, str, str, str]] = [
    ("hypertension", "nsaid", "warning", "NSAIDs can raise blood pressure."),
    ("kidney", "nsaid", "critical", "NSAIDs can damage weak kidneys."),
    ("ckd", "nsaid", "critical", "NSAIDs can damage weak kidneys."),
    ("asthma", "beta_blocker", "warning", "Beta blockers can trigger asthma."),
    ("ulcer", "nsaid", "warning", "NSAIDs can cause stomach bleeding."),
    ("heart failure", "ccb", "info", "Check the calcium channel blocker type in heart failure."),
]

# Cross reactivity between allergy groups: allergy group -> {drug group: (severity, message)}
CROSS_ALLERGY: dict[str, dict[str, tuple[str, str]]] = {
    "penicillin": {"cephalosporin": ("warning", "Penicillin allergy: some people also react to cephalosporins.")},
    "cephalosporin": {"penicillin": ("warning", "Cephalosporin allergy: some people also react to penicillins.")},
}

_BY_NAME: dict[str, Drug] = {}
for _drug in DRUGS:
    _BY_NAME[_drug.generic] = _drug
    for _a in _drug.aliases:
        _BY_NAME[_a] = _drug
_NAMES = sorted(_BY_NAME, key=len, reverse=True)
_PATTERN = re.compile(r"(?<![\w])(" + "|".join(re.escape(n) for n in _NAMES) + r")(?![\w])", re.IGNORECASE)


def find_drug(text: str) -> Drug | None:
    return _BY_NAME.get((text or "").strip().lower())


def scan_text(text: str) -> list[tuple[Drug, str, int, int]]:
    """Every drug mentioned, as (drug, matched text, start, end), in reading order, no overlaps."""
    return [(_BY_NAME[m.group(1).lower()], m.group(1), m.start(), m.end()) for m in _PATTERN.finditer(text or "")]


def matches(drug: Drug, ref: str) -> bool:
    """Does a generic name or 'class:<cls>' reference include this drug?"""
    return drug.cls == ref[6:] if ref.startswith("class:") else drug.generic == ref
