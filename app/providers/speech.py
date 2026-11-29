"""Speech to text, translation and text to speech. Sarvam when SARVAM_API_KEY is set, else an offline fake.

The fake exists so the whole pipeline runs with no key and no microphone: it "hears" audio that carries the marker
NIRAMAYA-SPEECH: followed by UTF-8 text and a zero byte (see encode_fake_speech). Real audio gets no transcript.
"""
from collections import OrderedDict
import base64
import io
import logging
import math
import re
import struct
import wave
from dataclasses import dataclass

import httpx

from app.config import get_settings

log = logging.getLogger("niramaya.speech")
MARK = b"NIRAMAYA-SPEECH:"
SARVAM = "https://api.sarvam.ai"
SARVAM_CODES = {"en": "en-IN", "hi": "hi-IN", "ml": "ml-IN", "ta": "ta-IN", "te": "te-IN", "kn": "kn-IN",
                "bn": "bn-IN", "mr": "mr-IN", "pa": "pa-IN", "gu": "gu-IN"}


class SpeechError(Exception):
    """A configured provider failed. The caller decides how to degrade."""


@dataclass
class Transcript:
    text: str
    language: str | None
    engine: str  # "fake" | "sarvam"


def encode_fake_speech(text: str, seconds: float = 1.5) -> bytes:
    """PCM16 16 kHz bytes that the fake recogniser understands. Used by tests and the device simulator."""
    body = MARK + text.encode() + b"\x00"
    return body.ljust(int(16000 * 2 * seconds), b"\x00")


def guess_language(text: str) -> str:
    for ch in text:
        o = ord(ch)
        if 0x0900 <= o <= 0x097F: return "hi"
        if 0x0D00 <= o <= 0x0D7F: return "ml"
        if 0x0B80 <= o <= 0x0BFF: return "ta"
        if 0x0C00 <= o <= 0x0C7F: return "te"
        if 0x0C80 <= o <= 0x0CFF: return "kn"
        if 0x0980 <= o <= 0x09FF: return "bn"
        if 0x0A00 <= o <= 0x0A7F: return "pa"
        if 0x0A80 <= o <= 0x0AFF: return "gu"
    return "en"


def wav_bytes(pcm: bytes, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _key() -> str:
    return get_settings().sarvam_api_key


async def transcribe(pcm: bytes, language: str | None) -> Transcript:
    if not _key() or MARK in pcm:  # simulator audio carries the marker, real microphone audio never does
        texts, i = [], 0
        while (j := pcm.find(MARK, i)) != -1:
            end = pcm.find(b"\x00", j + len(MARK))
            end = len(pcm) if end == -1 else end
            texts.append(pcm[j + len(MARK):end].decode("utf-8", errors="replace").strip())
            i = end
        text = " ".join(t for t in texts if t)
        return Transcript(text, guess_language(text) if text else None, "fake")
    s = get_settings()
    try:
        from app.providers.speech_http import client
        r = await client().post(f"{SARVAM}/speech-to-text", headers={"api-subscription-key": _key()},
                                data={"model": s.sarvam_stt_model, "mode": "transcribe",
                                      "language_code": SARVAM_CODES.get(language or "", "unknown")},
                                files={"file": ("audio.wav", wav_bytes(pcm), "audio/wav")})
        r.raise_for_status()
        j = r.json()
        code = (j.get("language_code") or "")[:2] or language
        return Transcript((j.get("transcript") or "").strip(), code, "sarvam")
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("sarvam stt failed: %s", type(exc).__name__)
        raise SpeechError("Speech to text is unavailable.") from exc


async def translate(text: str, source: str, target: str) -> tuple[str, bool]:
    """Returns (text, was_translated). Without a key the original is returned and was_translated is False."""
    if source == target or not text.strip():
        return text, False
    if not _key():
        return text, False
    s = get_settings()
    try:
        from app.providers.speech_http import client
        r = await client().post(f"{SARVAM}/translate", headers={"api-subscription-key": _key()},
                                json={"input": text, "source_language_code": SARVAM_CODES.get(source, "auto"),
                                      "target_language_code": SARVAM_CODES[target], "model": s.sarvam_translate_model})
        r.raise_for_status()
        out = r.json().get("translated_text")
        return (out, True) if out else (text, False)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("sarvam translate failed: %s", type(exc).__name__)
        return text, False


def _beeps(text: str) -> bytes:
    """Offline stand-in for a voice: one short tone per word, so clients have real audio to play."""
    rate, out = 16000, bytearray()
    for i, _ in enumerate(text.split() or ["."]):
        f = 330 + (i % 5) * 55
        for n in range(int(rate * 0.09)):
            out += struct.pack("<h", int(6000 * math.sin(2 * math.pi * f * n / rate)))
        out += b"\x00\x00" * int(rate * 0.03)
    return wav_bytes(bytes(out), rate)


_CITE = re.compile(r"\s*(?:\[\s*\d+(?:\s*[,;\u2013-]\s*\d+)*\s*\]|\(\s*\d+(?:\s*[,;]\s*\d+)*\s*\)|[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+)")
_UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|\b[0-9a-f]{8}-\.\.\.", re.I)
_URL = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|gov|edu|in|io|co\.in|ac\.in)\b\S*", re.I)
_NOISE_LINE = re.compile(r"^\s*(?:sources?\s*:|rule findings, quoted as written|decision support|draft\b|disclaimer|the model'?s own wording|some of the model'?s wording|the language model was unavailable|access until|patient id)", re.I)
_IDS = re.compile(r",?\s*\bpatient id\b\s*,?|,?\s*\baccess until\b[^.\n]*\.?", re.I)
_LABEL = re.compile(r"\b(?:From your knowledge base|From your earlier consults|External, not reviewed|Rule findings, quoted as written by the rules)\s*:\s*", re.I)
_UNITS = {"en": {"mg": "milligrams", "mcg": "micrograms", "ml": "millilitres", "g": "grams"}, "hi": {"mg": "मिलीग्राम", "mcg": "माइक्रोग्राम", "ml": "मिलीलीटर", "g": "ग्राम"},
          "pa": {"mg": "ਮਿਲੀਗ੍ਰਾਮ", "mcg": "ਮਾਈਕ੍ਰੋਗ੍ਰਾਮ", "ml": "ਮਿਲੀਲੀਟਰ", "g": "ਗ੍ਰਾਮ"}}
SPEAK_WORDS = 60  # hard cap on what is read aloud


def speakable(text: str, language: str = "en") -> str:
    """The only text any voice path may send to text to speech: no citation markers, ids, urls, notes, disclaimers or labels, units said in words, at most SPEAK_WORDS words
    (cut at a sentence end where it can). Choosing the few sentences worth saying is the caller's job (agents/voice_text.py). The full answer stays on screen."""
    t = re.sub(r",\s*\.", ".", _IDS.sub(lambda m: "." if "access" in m.group(0).lower() else "", _UUID.sub(" ", _CITE.sub("", text or ""))))
    t = _URL.sub(" ", t)
    kept = [ln for ln in re.split(r"\n+", t) if ln.strip() and not _NOISE_LINE.match(ln)]
    t = _LABEL.sub("", " ".join(kept))
    t = re.sub(r"[*_`#>|]+", " ", t)
    units = _UNITS.get(language)
    if units:
        t = re.sub(r"(?<=\d)\s?(mg|mcg|ml|g)\b", lambda m: " " + units[m.group(1)], t)
    words = re.sub(r"\s+", " ", t).strip().split(" ")
    if len(words) <= SPEAK_WORDS:
        return " ".join(words).strip()
    cut = " ".join(words[:SPEAK_WORDS])
    end = max(cut.rfind(c) for c in (". ", "? ", "! ", "\u0964 "))
    return cut[:end + 1] if end > len(cut) // 2 else cut


_TTS_CACHE: "OrderedDict[tuple, tuple[bytes, str]]" = OrderedDict()
_TTS_CACHE_MAX = 200


async def synthesize(text: str, language: str) -> tuple[bytes, str]:
    """Same text, language and voice is paid for once: repeats come from a small in-memory cache."""
    s = get_settings()
    text = speakable(text, language)  # every voice path ends here, so a new path cannot read out citations or notes. The cache key uses the cleaned text
    if not text:
        return _beeps("."), "fake"
    key = (text[:1500], language, s.sarvam_tts_speaker, s.sarvam_tts_model)
    if key in _TTS_CACHE:
        _TTS_CACHE.move_to_end(key)
        return _TTS_CACHE[key]
    out = await _synthesize(text, language)
    if out[1] != "fake":
        _TTS_CACHE[key] = out
        while len(_TTS_CACHE) > _TTS_CACHE_MAX:
            _TTS_CACHE.popitem(last=False)
    return out


async def _synthesize(text: str, language: str) -> tuple[bytes, str]:
    """Returns (wav bytes, engine): Sarvam when its key is set, else an offline stand-in."""
    if not _key():
        return _beeps(text), "fake"
    s = get_settings()
    try:
        from app.providers.speech_http import client
        r = await client().post(f"{SARVAM}/text-to-speech", headers={"api-subscription-key": _key()},
                                json={"text": text[:1500], "target_language_code": SARVAM_CODES.get(language, "en-IN"),
                                      "speaker": s.sarvam_tts_speaker, "model": s.sarvam_tts_model})
        r.raise_for_status()
        return base64.b64decode(r.json()["audios"][0]), "sarvam"
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        log.warning("sarvam tts failed: %s", type(exc).__name__)
        raise SpeechError("Text to speech is unavailable.") from exc
