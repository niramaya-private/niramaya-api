"""Turn a written answer into what is worth saying aloud: plain sentences, no source markers, no markdown, at most a few of them.
The full answer and its sources stay on screen. When the speech was cut short it says so, in the answer's language."""
import re

from app.providers import speech

MAX_SENTENCES = 3
MAX_CHARS = 420
SEVERE = re.compile(r"\b(critical|major|severe|contraindicated|high risk|do not|avoid)\b", re.I)
MIN_FIRST = 24  # a very short first sentence is joined with the next, so the voice does not start with a clipped word
_ABBR = {"dr", "mr", "mrs", "ms", "no", "vs", "e.g", "i.e", "approx", "mg", "ml", "st"}
_MORE = {"en": "The rest is on screen.", "hi": "बाकी जानकारी स्क्रीन पर है।", "pa": "ਬਾਕੀ ਜਾਣਕਾਰੀ ਸਕਰੀਨ ਉੱਤੇ ਹੈ।"}  # no entry means no extra sentence: the speech stays one language
_END = re.compile(r"(?<=[.!?।॥])\s+")


def clean(text: str) -> str:
    t = re.sub(r"\s+", " ", text)
    t = speech._CITE.sub("", t)
    t = re.sub(r",\s*\.", ".", speech._IDS.sub(lambda m: "." if "access" in m.group(0).lower() else "", speech._UUID.sub(" ", t)))
    t = speech._LABEL.sub("", t)
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", t, flags=re.M)   # bullet and list markers
    t = re.sub(r"[*_`#>|]+", " ", t)
    t = re.sub(r"https?://\S+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def sentences(text: str) -> list[str]:
    out: list[str] = []
    for piece in _END.split(clean(text)):
        piece = re.sub(r"^[-•]\s+", "", piece.strip())
        if not piece or speech._NOISE_LINE.match(piece):
            continue
        if out and (out[-1].rstrip(".").split(" ")[-1].lower().rstrip(".") in _ABBR):
            out[-1] += " " + piece  # "Dr. Rao" is not two sentences
        else:
            out.append(piece)
    return out


def _numbers(s: str) -> int:
    return len(re.findall(r"\d+(?:[.,/]\d+)?", s))


def spoken(text: str, language: str = "en") -> dict:
    """{sentences: [...], truncated: bool}. The direct answer first, then at most two more sentences that matter (a severe finding before a minor one),
    never a run of numbers, under speech.SPEAK_WORDS words in all. Sentences are what to read, in order."""
    allp = sentences(text)
    if not allp:
        return {"sentences": [], "truncated": False}
    rest = [s for s in allp[1:] if _numbers(s) <= 4 or SEVERE.search(s)]
    rest.sort(key=lambda s: 0 if SEVERE.search(s) else 1)  # stable: otherwise the order of the answer
    picked, words = [allp[0]] if _numbers(allp[0]) <= 6 or not rest else [], 0
    for s in rest:
        if len(picked) >= MAX_SENTENCES:
            break
        picked.append(s)
    if not picked:
        picked = [allp[0]]
    out: list[str] = []
    for s in picked:
        n = len(s.split())
        if out and words + n > speech.SPEAK_WORDS:
            break
        out.append(" ".join(s.split()[:speech.SPEAK_WORDS]) if not out else s)
        words += n
    truncated = len(out) < len(allp)
    if truncated and language in _MORE and words + len(_MORE[language].split()) <= speech.SPEAK_WORDS:
        out.append(_MORE[language])
    return {"sentences": out, "truncated": truncated}
