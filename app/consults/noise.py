"""Silence and room noise make speech to text invent short phrases, often in another script ("Thank you", a Tamil or Korean
sign off). One safe rule drops them: a very short line from the microphone whose letters are all in a script the consult
cannot be in. The consult language decides which scripts are allowed: its own, plus Latin and Devanagari, because English and
Hindi are spoken in every consult. A long line or a mixed one is never dropped, and typed lines are never checked."""
import unicodedata

SCRIPT = {"en": "LATIN", "hi": "DEVANAGARI", "mr": "DEVANAGARI", "ml": "MALAYALAM", "ta": "TAMIL", "te": "TELUGU", "kn": "KANNADA",
          "bn": "BENGALI", "gu": "GUJARATI", "pa": "GURMUKHI", "od": "ORIYA"}
SHORT = 24  # characters


def _script(ch: str) -> str:
    try:
        return unicodedata.name(ch).split(" ")[0]
    except ValueError:
        return "OTHER"


def is_noise(text: str, language: str | None) -> bool:
    own = SCRIPT.get((language or "").lower()[:2])
    t = (text or "").strip()
    if not own or not t or len(t) > SHORT:
        return False
    scripts = {_script(c) for c in t if c.isalpha()}
    return bool(scripts) and not scripts & {own, "LATIN", "DEVANAGARI"}
