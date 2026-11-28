"""The voice output path: one shared HTTP client (keep-alive, so TLS is set up once) and parallel synthesis of several sentences.
Sarvam makes the audio; speech.py holds the single-shot calls and the clip cache."""
import asyncio
import io
import time
import wave
from collections.abc import AsyncIterator

import httpx

from app.config import get_settings
from app.providers import speech

_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    """One client for every speech call. Connections stay open between sentences, so only the first call pays for TLS."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(45, connect=8), limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=120))
    return _client


async def warm() -> dict[str, float]:
    """Open (and keep) a connection to Sarvam so the first real call skips DNS and TLS. Returns ms per host."""
    out: dict[str, float] = {}
    targets = [("sarvam", speech.SARVAM + "/")] if get_settings().sarvam_api_key else []

    async def one(name: str, url: str):
        t = time.perf_counter()
        try:
            await client().get(url, timeout=6)
        except httpx.HTTPError:
            pass  # a 404 is fine, the connection is what matters; an error only means the first call pays
        out[name] = round((time.perf_counter() - t) * 1000)
    await asyncio.gather(*(one(n, u) for n, u in targets))
    return out


def _wav_to_pcm(wav: bytes) -> tuple[bytes, int]:
    with wave.open(io.BytesIO(wav)) as w:
        return w.readframes(w.getnframes()), w.getframerate()


async def open_stream(text: str, language: str) -> tuple[int, str, AsyncIterator[bytes], dict[str, float]]:
    """Returns (sample rate, engine, PCM chunk iterator, timings). Sarvam makes the whole clip, then it is sent in chunks; offline it is tones.
    Raises SpeechError if Sarvam is configured and fails."""
    t0 = time.perf_counter()
    wav, engine = await speech.synthesize(text, language)
    pcm, rate = _wav_to_pcm(wav)

    async def whole():
        for i in range(0, len(pcm), 16384):
            yield pcm[i:i + 16384]
    return rate, engine, whole(), {"tts_first": round((time.perf_counter() - t0) * 1000)}


def start_part(text: str, language: str) -> "asyncio.Task[tuple[int, str, bytes]]":
    """Begin speaking one sentence in the background and return the task. A caller that learns its sentences one by one starts each as it appears,
    so speech is being made while the rest of the answer is still being written."""
    async def one():
        rate, engine, it, _ = await open_stream(text, language)
        return rate, engine, b"".join([c async for c in it])
    return asyncio.create_task(one())


async def join_parts(tasks: "list[asyncio.Task[tuple[int, str, bytes]]]", texts: list[str], language: str) -> tuple[bytes, str]:
    """The finished sentences in order as one WAV. Raises SpeechError when a configured provider failed for any of them."""
    try:
        got = await asyncio.gather(*tasks)
    except httpx.HTTPError as exc:
        raise speech.SpeechError("Text to speech is unavailable.") from exc
    rate, engine = got[0][0], got[0][1]
    return speech.wav_bytes(b"".join(g[2] for g in got), rate), engine


def cancel_parts(tasks: "list[asyncio.Task]") -> None:
    for t in tasks:
        t.cancel()
