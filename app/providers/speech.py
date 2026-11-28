"""Speech to text, translation and text to speech. Sarvam when SARVAM_API_KEY is set, else an offline fake.

The fake exists so the whole pipeline runs with no key and no microphone: it "hears" audio that carries the marker
NIRAMAYA-SPEECH: followed by UTF-8 text and a zero byte (see encode_fake_speech). Real audio gets no transcript.
"""
from collections import OrderedDict
import base64
import io
import logging
import math
import os
import struct
import wave
from dataclasses import dataclass

import httpx

from app.config import get_settings

log = logging.getLogger("niramaya.speech")
MARK = b"NIRAMAYA-SPEECH:"
SARVAM = "https://api.sarvam.ai"
SARVAM_CODES = {"en": "en-IN", "hi": "hi-IN", "ml": "ml-IN", "ta": "ta-IN", "te": "te-IN", "kn": "kn-IN",
                "bn": "bn-IN", "mr": "mr-IN"}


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


# One calm voice per language (Cartesia voice ids, chosen from its public voice list). Override one with CARTESIA_VOICE_<LANG>.
CARTESIA_VOICES = {
    "en": "db6b0ed5-d5d3-463d-ae85-518a07d3c2b4", "hi": "e6b71342-48f1-4c70-a13a-d197b176ff24", "ta": "fb7d8d97-9730-4165-bd79-36b5ce61b5f2",
    "te": "4418bb06-8329-49a1-bb11-53bb64ca0547", "kn": "414a9c07-766e-4eab-87b2-805d424516e8", "ml": "1dfdbd43-1273-4b59-a6ee-73695681486a",
    "bn": "9c35520a-73f9-4c9e-b6c6-69027a3819bd", "mr": "fc0401bc-6eb0-4468-946c-fea5594522b4",
}


async def _cartesia(text: str, language: str) -> bytes:
    s = get_settings()
    voice = os.environ.get(f"CARTESIA_VOICE_{language.upper()}") or CARTESIA_VOICES.get(language) or CARTESIA_VOICES["en"]
    from app.providers.speech_http import client
    r = await client().post("https://api.cartesia.ai/tts/bytes",
                            headers={"X-API-Key": s.cartesia_api_key, "Cartesia-Version": "2025-04-16"},
                            json={"model_id": s.cartesia_model, "transcript": text[:1500], "voice": {"mode": "id", "id": voice},
                                  "language": language if language in CARTESIA_VOICES else "en",
                                  "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24000}})
    r.raise_for_status()
    if len(r.content) < 200:
        raise httpx.HTTPError("empty audio")
    return wav_bytes(r.content, 24000)  # proper header, so every player accepts it


_TTS_CACHE: "OrderedDict[tuple, tuple[bytes, str]]" = OrderedDict()
_TTS_CACHE_MAX = 200


async def synthesize(text: str, language: str) -> tuple[bytes, str]:
    """Same text, language and voice is paid for once: repeats come from a small in-memory cache."""
    s = get_settings()
    key = (text[:1500], language, s.tts_provider, s.sarvam_tts_speaker, s.sarvam_tts_model)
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
    """Returns (wav bytes, engine). Cartesia speaks when its key is set, then Sarvam, then an offline stand-in."""
    pref = get_settings().tts_provider
    if get_settings().cartesia_api_key and pref in ("auto", "cartesia"):
        try:
            return await _cartesia(text, language), "cartesia"
        except httpx.HTTPError as exc:
            log.warning("cartesia tts failed (%s), trying the next voice", type(exc).__name__)
    if not _key():
        if get_settings().cartesia_api_key and pref != "sarvam":
            raise SpeechError("Text to speech is unavailable.")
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
