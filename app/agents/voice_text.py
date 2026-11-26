"""Turn a written answer into what is worth saying aloud: plain sentences, no source markers, no markdown, at most a few of them.
The full answer and its sources stay on screen. When the speech was cut short it says so, in the answer's language."""
import re

MAX_SENTENCES = 3
MAX_CHARS = 420
MIN_FIRST = 24  # a very short first sentence is joined with the next, so the voice does not start with a clipped word
_ABBR = {"dr", "mr", "mrs", "ms", "no", "vs", "e.g", "i.e", "approx", "mg", "ml", "st"}
_MORE = {"en": "The rest is on screen.", "hi": "बाकी जानकारी स्क्रीन पर है।"}
_END = re.compile(r"(?<=[.!?।॥])\s+")


def clean(text: str) -> str:
    t = re.sub(r"\s*\[\d+(?:\s*,\s*\d+)*\]", "", text)          # [1] [2, 3]
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", t, flags=re.M)   # bullet and list markers
    t = re.sub(r"[*_`#>|]+", " ", t)
    t = re.sub(r"https?://\S+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def sentences(text: str) -> list[str]:
    out: list[str] = []
    for piece in _END.split(clean(text)):
        piece = re.sub(r"^[-•]\s+", "", piece.strip())
        if not piece:
            continue
        if out and (out[-1].rstrip(".").split(" ")[-1].lower().rstrip(".") in _ABBR):
            out[-1] += " " + piece  # "Dr. Rao" is not two sentences
        else:
            out.append(piece)
    return out


def spoken(text: str, language: str = "en") -> dict:
    """{sentences: [...], truncated: bool}. Sentences are what to read, in order; the client may speak them one after another."""
    allp = sentences(text)
    picked: list[str] = []
    total = 0
    for s in allp:
        if picked and (len(picked) >= MAX_SENTENCES or total + len(s) > MAX_CHARS):
            break
        picked.append(s)
        total += len(s)
    if len(picked) > 1 and len(picked[0]) < MIN_FIRST:
        picked[:2] = [picked[0] + " " + picked[1]]
    truncated = len(picked) < len(allp)
    if truncated:
        picked.append(_MORE.get(language, _MORE["en"]))
    return {"sentences": picked, "truncated": truncated}
