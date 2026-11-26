"""The fast voice output path: one shared HTTP client (keep-alive, so TLS is set up once), Cartesia streaming PCM, a small
LRU of finished clips and parallel synthesis of several sentences. speech.py keeps the single-shot calls; this module adds speed.
"""
import asyncio
import io
import logging
import os
import time
import wave
from collections import OrderedDict
from collections.abc import AsyncIterator

import httpx

from app.config import get_settings
from app.providers import speech

log = logging.getLogger("niramaya.speech.fast")
CARTESIA_URL = "https://api.cartesia.ai/tts/bytes"
CARTESIA_RATE = 24000
_client: httpx.AsyncClient | None = None
# Cartesia's plan allows 2 requests at the same time (a third gets 429). Every streaming call waits for one of these slots; raise CARTESIA_CONCURRENCY with a bigger plan.
_slots = asyncio.Semaphore(int(os.environ.get("CARTESIA_CONCURRENCY", "2")))
SLOT_WAIT = 6.0
_cache: "OrderedDict[tuple[str, str, str], tuple[bytes, int, str]]" = OrderedDict()
CACHE_MAX, CACHE_CLIP_MAX = 128, 2_000_000


def client() -> httpx.AsyncClient:
    """One client for every speech call. Connections stay open between sentences, so only the first call pays for TLS."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(45, connect=8), limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=120))
    return _client


async def warm() -> dict[str, float]:
    """Open (and keep) a connection to each speech provider so the first real call skips DNS and TLS. Returns ms per host."""
    out: dict[str, float] = {}
    s = get_settings()
    targets = ([("cartesia", "https://api.cartesia.ai/")] if s.cartesia_api_key else []) + ([("sarvam", speech.SARVAM + "/")] if s.sarvam_api_key else [])

    async def one(name: str, url: str):
        t = time.perf_counter()
        try:
            await client().get(url, timeout=6)
        except httpx.HTTPError:
            pass  # a 404 is fine, the connection is what matters; an error only means the first call pays
        out[name] = round((time.perf_counter() - t) * 1000)
    await asyncio.gather(*(one(n, u) for n, u in targets))
    return out


def _voice(language: str) -> str:
    return os.environ.get(f"CARTESIA_VOICE_{language.upper()}") or speech.CARTESIA_VOICES.get(language) or speech.CARTESIA_VOICES["en"]


def _cached(key):
    hit = _cache.get(key)
    if hit:
        _cache.move_to_end(key)
    return hit


def _remember(key, pcm: bytes, rate: int, engine: str):
    if 0 < len(pcm) <= CACHE_CLIP_MAX:
        _cache[key] = (pcm, rate, engine)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)


async def _cartesia_chunks(text: str, language: str) -> AsyncIterator[bytes]:
    s = get_settings()
    body = {"model_id": s.cartesia_model, "transcript": text[:1500], "voice": {"mode": "id", "id": _voice(language)},
            "language": language if language in speech.CARTESIA_VOICES else "en",
            "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": CARTESIA_RATE}}
    try:
        await asyncio.wait_for(_slots.acquire(), SLOT_WAIT)
    except asyncio.TimeoutError:
        raise httpx.ConnectTimeout("no free Cartesia slot")
    try:
        for attempt in (0, 1):
            async with client().stream("POST", CARTESIA_URL, headers={"X-API-Key": s.cartesia_api_key, "Cartesia-Version": "2025-04-16"}, json=body) as r:
                if r.status_code == 429 and attempt == 0:  # another process is using the plan's slots: one short retry
                    await r.aread()
                    await asyncio.sleep(0.3)
                    continue
                if r.status_code != 200:
                    await r.aread()
                    raise httpx.HTTPStatusError("cartesia", request=r.request, response=r)
                async for part in r.aiter_bytes():
                    yield part
                return
    finally:
        _slots.release()


def _wav_to_pcm(wav: bytes) -> tuple[bytes, int]:
    with wave.open(io.BytesIO(wav)) as w:
        return w.readframes(w.getnframes()), w.getframerate()


def _aligned(source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Every chunk holds whole 16 bit samples, so the browser can turn each one straight into audio."""
    async def gen():
        carry = b""
        try:
            async for part in source:
                data = carry + part
                cut = len(data) - (len(data) % 2)
                carry = data[cut:]
                if cut:
                    yield data[:cut]
        finally:
            await source.aclose()  # type: ignore[attr-defined]
    return gen()


async def open_stream(text: str, language: str) -> tuple[int, str, AsyncIterator[bytes], dict[str, float]]:
    """Start speaking: returns (sample rate, engine, PCM chunk iterator, timings) once the FIRST audio is in hand.
    Order: a cached clip, Cartesia streaming, Sarvam (whole clip), then the offline tone voice. Raises SpeechError if a configured provider fails."""
    s = get_settings()
    pref, t0 = s.tts_provider, time.perf_counter()
    key = (language, _voice(language), text)
    hit = _cached(key)
    if hit:
        pcm, rate, engine = hit

        async def replay():
            for i in range(0, len(pcm), 16384):
                yield pcm[i:i + 16384]
        return rate, engine, replay(), {"tts_first": round((time.perf_counter() - t0) * 1000), "cache": 1}
    if s.cartesia_api_key and pref in ("auto", "cartesia"):
        src = _aligned(_cartesia_chunks(text, language))
        try:
            first = await src.__anext__()
        except (httpx.HTTPError, StopAsyncIteration) as exc:
            log.warning("cartesia stream failed (%s), trying the next voice", type(exc).__name__)
        else:
            timings = {"tts_first": round((time.perf_counter() - t0) * 1000), "cache": 0}

            async def chain():
                got = [first]
                try:
                    yield first
                    async for part in src:
                        got.append(part)
                        yield part
                    _remember(key, b"".join(got), CARTESIA_RATE, "cartesia")
                finally:
                    await src.aclose()  # frees the Cartesia slot even when the browser stops listening
            return CARTESIA_RATE, "cartesia", chain(), timings
    wav, engine = await speech.synthesize(text, language)  # Sarvam, or the offline tones, or SpeechError
    pcm, rate = _wav_to_pcm(wav)

    async def whole():
        for i in range(0, len(pcm), 16384):
            yield pcm[i:i + 16384]
    return rate, engine, whole(), {"tts_first": round((time.perf_counter() - t0) * 1000), "cache": 0}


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
    if any(g[0] != rate for g in got):  # mixed providers mid answer: one call so the sample rate is the same throughout
        return await speech.synthesize(" ".join(texts), language)
    return speech.wav_bytes(b"".join(g[2] for g in got), rate), engine


def cancel_parts(tasks: "list[asyncio.Task]") -> None:
    for t in tasks:
        t.cancel()
