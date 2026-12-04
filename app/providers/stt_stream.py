"""Live speech to text while the doctor is still talking.

The browser sends 16 kHz mono PCM chunks as they are recorded. Here they are kept (always, so a fallback never loses audio) and, when a Sarvam key is set,
forwarded to Sarvam's streaming socket (wss://api.sarvam.ai/speech-to-text/ws). Sarvam cuts the audio into utterances with its own speech detection and
sends each finished one as a data message, so most of the words are already known when Stop is pressed. Stop sends a flush: only the tail is left to hear.

If the upstream socket cannot open, closes or says nothing after the flush, the buffered audio goes through the ordinary one-shot call instead.
Without a key the offline recogniser reads the buffer (it finds the simulator marker), so the whole path runs with no network.
"""
import asyncio
import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlencode

import websockets

from app.config import get_settings
from app.providers import speech

log = logging.getLogger("niramaya.stt.stream")
WS_URL = "wss://api.sarvam.ai/speech-to-text/ws"
FLUSH_WAIT = 1.3   # seconds to wait for the tail after the flush; no answer means nothing was left to hear
SETTLE = 0.15      # a second data message right behind the first is still part of the tail
MAX_PCM = 16000 * 2 * 120
QUIET_FOR = 60.0   # after the provider says its credits or quota are gone, do not open its socket again for this long: every turn would only wait for the same refusal
_down_until = 0.0


class LiveSTT:
    def __init__(self, language: str | None, on_partial: Callable[[str], Awaitable[None]]):
        self.code = speech.SARVAM_CODES.get(language or "", "unknown")
        self.on_partial = on_partial
        self.pcm = bytearray()
        self.segments: list[str] = []
        self.detected: str | None = language
        self.ws = None
        self.reader: asyncio.Task | None = None
        self.tail = asyncio.Event()
        self.flushed = False
        self.upstream_ok = False
        self.got_tail = False
        self.stats: dict[str, float] = {}

    async def open(self) -> None:
        if not get_settings().sarvam_api_key or time.monotonic() < _down_until:
            return
        q = urlencode({"model": get_settings().sarvam_stt_model, "mode": "transcribe", "language-code": self.code, "sample_rate": "16000", "flush_signal": "true"})
        try:
            self.ws = await websockets.connect(f"{WS_URL}?{q}", additional_headers={"Api-Subscription-Key": get_settings().sarvam_api_key}, open_timeout=4, max_size=2**20)
            self.upstream_ok = True
            self.reader = asyncio.create_task(self._read())
        except Exception as exc:  # any failure to open means the one-shot path will be used
            log.warning("sarvam stt socket did not open: %s", type(exc).__name__)

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg.get("type") != "data":
                    continue
                d = msg.get("data") or {}
                text = (d.get("transcript") or "").strip()
                if text:
                    self.segments.append(text)
                    self.detected = (d.get("language_code") or "")[:2] or self.detected
                    await self.on_partial(" ".join(self.segments))
                if self.flushed:
                    self.got_tail = True
                    self.tail.set()
        except Exception as exc:
            global _down_until
            reason = str(getattr(getattr(exc, "rcvd", None), "reason", "") or "")
            if "credit" in reason.lower() or "quota" in reason.lower():
                _down_until = time.monotonic() + QUIET_FOR
            log.info("sarvam stt socket ended: %s %s", type(exc).__name__, reason[:60])
        self.upstream_ok = False
        self.tail.set()

    async def feed(self, pcm: bytes) -> None:
        if len(self.pcm) + len(pcm) > MAX_PCM:
            raise ValueError("too long")
        self.pcm += pcm
        if self.ws is not None and speech.MARK in self.pcm[-(len(pcm) + len(speech.MARK)):]:
            await self.close()  # simulator audio: read offline, never send it to a provider
            self.ws, self.upstream_ok = None, False
        if self.upstream_ok and self.ws is not None:
            try:
                wav = speech.wav_bytes(pcm)
                await self.ws.send(json.dumps({"audio": {"data": base64.b64encode(wav).decode(), "sample_rate": "16000", "encoding": "audio/wav"}}))
            except Exception:
                self.upstream_ok = False
        elif self.ws is None and speech.MARK in self.pcm and not self.segments:
            res = await speech.transcribe(bytes(self.pcm), None)  # offline: the marker text is the live transcript
            if res.text:
                self.segments = [res.text]
                self.detected = res.language
                await self.on_partial(res.text)

    async def finish(self) -> speech.Transcript:
        """The end of speech: wait for the tail from Sarvam, or transcribe everything in one call when streaming did not work."""
        t0 = time.perf_counter()
        self.flushed = True
        if self.upstream_ok and self.ws is not None:
            try:
                await self.ws.send(json.dumps({"type": "flush"}))
                await asyncio.wait_for(self.tail.wait(), FLUSH_WAIT)
                await asyncio.sleep(SETTLE)
            except Exception:
                pass
        self.stats["flush_wait_ms"] = round((time.perf_counter() - t0) * 1000)
        if self.segments and (self.ws is None or self.got_tail or self.upstream_ok):  # a socket that died mid way may have lost the tail: use the whole buffer then
            return speech.Transcript(" ".join(self.segments), self.detected, "sarvam-stream" if self.ws is not None else "fake")
        self.stats["fallback"] = 1
        return await speech.transcribe(bytes(self.pcm), None if self.code == "unknown" else self.detected)  # may raise SpeechError

    async def close(self) -> None:
        if self.reader:
            self.reader.cancel()
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
