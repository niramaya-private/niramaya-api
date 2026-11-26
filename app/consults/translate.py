"""A spoken line in another language into English for the note reader. Numbers, doses and abbreviations (INR, ECG) are swapped for
placeholders first, because the translator turns INR into rupees and rewrites doses; a sentence that loses a placeholder stays as it was.
The original line is never changed: it stays on screen and is what the model reader sees."""
import re

from app.consults import hindi
from app.providers import speech

PROTECT = re.compile(r"\b[A-Z]{2,}[A-Za-z]*\b|\b\d[\d./-]*\s?(?:mg|mcg|g|ml|IU|units?|%)\B|\b\d[\d./-]*\b")


def _digits_kept(src: str, out: str) -> bool:
    """Every number in the source (Devanagari digits too) is still in the translation."""
    want = re.findall(r"\d+", src.translate(hindi.DIGITS))
    return all(w in re.sub(r"[,]", "", out) for w in want)


async def to_english(text: str, lang: str | None) -> tuple[str, str]:
    """(english for reading, status). The Hindi tables go first: a line they turn fully into English is used as it is, with no network.
    Otherwise the translator reads the original (numbers must survive, or the table version is kept). status is 'same', 'table',
    'translated' or 'unavailable' (no key, quota or a failure: the table version is returned and the screen says so)."""
    t = hindi.normalize(text)
    if not any(ord(c) > 0x0900 for c in t):
        return t, "same" if t == text else "table"
    src = lang if lang in speech.SARVAM_CODES and lang != "en" else speech.guess_language(text)
    if src == "en":
        return t, "table"
    out, did = await speech.translate(text[:900], src, "en")
    if did and _digits_kept(text, out):
        return _restore_facts(out, t), "translated"
    return t, "unavailable"


FACTS = [  # what the translator tends to drop and the tables read exactly: (is it already there, what to look for in the table version)
    (re.compile(r"\b(?:once|twice|thrice|three times|four times|\d+ times) a day|\bdaily\b|\bat night\b", re.I), re.compile(r"\b(?:once|twice|three times|four times|\d+ times) a day")),
    (re.compile(r"\bfor \d+ (?:days?|weeks?|months?)", re.I), re.compile(r"\bfor \d+ (?:days|weeks|months)")),
    (re.compile(r"\b(?:after|before|with) (?:food|meals?)|empty stomach", re.I), re.compile(r"\b(?:after|before|with) food|empty stomach")),
]
COMEBACK = re.compile(r"come back after \d+ (?:days|weeks|months)")


def _restore_facts(translation: str, table: str) -> str:
    """The translator is good with meaning and sloppy with "after food" and "for 5 days". Where the tables read one of those and the
    translation lacks it, put it back inside the sentence that names the medicine."""
    from app.drugs.catalog import scan_text
    add = [m.group(0) for have, find in FACTS for m in [find.search(table)] if m and not have.search(translation)]
    sents = re.split(r"(?<=[.!?])\s+", translation.strip())
    if add:
        i = next((n for n, x in enumerate(sents) if scan_text(x)), None)
        if i is not None:
            sents[i] = sents[i].rstrip(".!? ") + " " + " ".join(add) + "."
    out = " ".join(sents)
    m = COMEBACK.search(table)
    if m and not re.search(r"come back after|follow[- ]?up (?:after|in)|review (?:after|in)", out, re.I):
        out += " " + m.group(0).capitalize() + "."
    return out
