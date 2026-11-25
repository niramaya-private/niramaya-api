"""Names for common tests and lab analytes, so 'sugar test' and 'FBS' and 'Fasting Blood Sugar' are one thing.
Illustrative list for the capstone, not a coding system. A name with no match has code None and is matched by exact text only."""
import re

ANALYTES: dict[str, tuple[str, ...]] = {
    "hba1c": ("hba1c", "hb a1c", "a1c", "glycated hemoglobin", "glycosylated haemoglobin", "glycated haemoglobin"),
    "fasting_glucose": ("fasting glucose", "fasting blood sugar", "fbs", "fasting plasma glucose", "fpg", "fasting sugar"),
    "pp_glucose": ("post prandial glucose", "postprandial glucose", "ppbs", "pp sugar", "post meal sugar", "pp glucose"),
    "random_glucose": ("random glucose", "random blood sugar", "rbs", "blood sugar", "blood glucose"),
    "hemoglobin": ("hemoglobin", "haemoglobin", "hb", "hgb"),
    "creatinine": ("creatinine", "serum creatinine", "kidney function", "kft", "rft"),
    "urea": ("urea", "blood urea", "bun"),
    "cholesterol": ("total cholesterol", "cholesterol", "lipid profile", "lipids"),
    "ldl": ("ldl", "ldl cholesterol"),
    "hdl": ("hdl", "hdl cholesterol"),
    "triglycerides": ("triglycerides", "tg"),
    "tsh": ("tsh", "thyroid", "thyroid stimulating hormone", "thyroid profile"),
    "vitamin_d": ("vitamin d", "25 oh vitamin d", "25-hydroxy vitamin d"),
    "vitamin_b12": ("vitamin b12", "b12", "cobalamin"),
    "sgpt": ("sgpt", "alt", "alanine aminotransferase", "liver function", "lft"),
    "sgot": ("sgot", "ast", "aspartate aminotransferase"),
    "wbc": ("wbc", "white blood cell", "tlc", "total leucocyte count", "cbc", "complete blood count"),
    "platelets": ("platelets", "platelet count", "plt"),
    "crp": ("crp", "c reactive protein"),
    "uric_acid": ("uric acid",),
    "ecg": ("ecg", "ekg", "electrocardiogram"),
    "xray_chest": ("chest x-ray", "chest xray", "cxr", "x-ray chest"),
    "urine": ("urine routine", "urine test", "urinalysis", "urine r/m"),
}
_ALIAS = sorted(((a, k) for k, v in ANALYTES.items() for a in v), key=lambda x: -len(x[0]))


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower().replace("-", " "))).strip()


def canon(text: str) -> str | None:
    """Canonical code for a test or analyte name, or None. Longest alias wins, whole words only."""
    t = f" {norm(text)} "
    for alias, key in _ALIAS:
        if f" {norm(alias)} " in t:
            return key
    return None


def find_tests(sentence: str) -> list[str]:
    """Known tests mentioned in a sentence, as the spoken names."""
    t = f" {norm(sentence)} "
    out, seen = [], set()
    for alias, key in _ALIAS:
        if f" {norm(alias)} " in t and key not in seen:
            seen.add(key)
            out.append(alias.upper() if len(alias) <= 5 else alias.title())
    return out
