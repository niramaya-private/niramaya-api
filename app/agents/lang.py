"""The language of a doctor turn. The doctor's words may be in any supported script. The model and the grounded check work in English,
so a non English question is translated to English first (the original stays for display) and the final grounded answer is translated back."""
from app.config import LANGUAGES
from app.providers import speech


def resolve(text: str, chosen: str | None) -> tuple[str, str]:
    """(script language of the question, language of the answer). Auto (or nothing) means the answer follows the language spoken or typed."""
    script = speech.guess_language(text)
    if chosen and chosen != "auto" and chosen in LANGUAGES:
        return script, chosen
    return script, script


async def to_english(text: str, script: str) -> tuple[str, bool]:
    """One short Sarvam call. On any failure the original text is returned, so the turn still runs."""
    if script == "en" or script not in speech.SARVAM_CODES:
        return text, False
    return await speech.translate(text[:900], script, "en")
