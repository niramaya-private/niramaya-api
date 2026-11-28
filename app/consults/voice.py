"""Who is speaking, from the VOICE. A small speaker embedding model (WeSpeaker ResNet34, 26 MB, ONNX, CPU only) turns a stretch of speech
into 256 numbers; the same person gives numbers that point the same way (cosine similarity). Everything is optional: with no model file or
no onnxruntime, embed() returns None and the callers fall back to the word guess in diarize.py. No audio is kept by this module."""
import logging
import os
import threading

try:
    import numpy as np
    import onnxruntime as ort
except ImportError:  # the model is an extra; the consult works without it
    np = ort = None

log = logging.getLogger("niramaya.voice")
MODEL = os.environ.get("VOICE_MODEL", "/srv/models/wespeaker_resnet34_lm.onnx")
RATE = 16000
MIN_SECONDS = 1.2          # a shorter stretch is too little to tell people apart
_lock = threading.Lock()
_session = None
_failed = False
_mel = None


def available() -> bool:
    return np is not None and os.path.exists(MODEL) and not _failed


def _load():
    global _session, _failed
    with _lock:
        if _session is None and not _failed:
            try:
                o = ort.SessionOptions()
                o.intra_op_num_threads = 2
                _session = ort.InferenceSession(MODEL, o, providers=["CPUExecutionProvider"])
            except Exception:
                log.exception("voice model could not be loaded")
                _failed = True
    return _session


def _mel_bank():
    """80 triangular mel filters on a 512 point FFT, 20 Hz to 8 kHz, as Kaldi builds them."""
    global _mel
    if _mel is None:
        hz2mel = lambda f: 1127.0 * np.log(1.0 + f / 700.0)  # noqa: E731
        lo, hi = hz2mel(20.0), hz2mel(8000.0)
        pts = lo + (hi - lo) * np.arange(82) / 81.0
        fbin = hz2mel(np.arange(257) * RATE / 512.0)
        bank = np.zeros((80, 257), dtype=np.float32)
        for m in range(80):
            l, c, r = pts[m], pts[m + 1], pts[m + 2]
            up, down = (fbin - l) / (c - l), (r - fbin) / (r - c)
            bank[m] = np.maximum(0.0, np.minimum(up, down))
        _mel = bank
    return _mel


def fbank(pcm: bytes):
    """16 kHz mono PCM16 bytes to (frames, 80) log mel features with the mean removed over time."""
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if len(x) < 400:
        return None
    n = 1 + (len(x) - 400) // 160
    idx = np.arange(400)[None, :] + 160 * np.arange(n)[:, None]
    f = x[idx]
    f = f - f.mean(axis=1, keepdims=True)
    f = np.concatenate([f[:, :1] * (1 - 0.97), f[:, 1:] - 0.97 * f[:, :-1]], axis=1)
    f = f * np.hamming(400).astype(np.float32)
    spec = np.abs(np.fft.rfft(f, 512, axis=1)) ** 2
    mel = np.log(np.maximum(spec @ _mel_bank().T, 1.19e-7))
    return (mel - mel.mean(axis=0, keepdims=True)).astype(np.float32)


def speech_seconds(pcm: bytes) -> float:
    """Seconds that are louder than the room: silence tells nothing about who is speaking."""
    if np is None or len(pcm) < 800:
        return 0.0
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    n = len(x) // 320
    e = np.sqrt((x[:n * 320].reshape(n, 320) ** 2).mean(axis=1))
    return float((e > max(120.0, 0.12 * np.percentile(e, 95))).sum() * 0.02)


def embed(pcm: bytes) -> list[float] | None:
    """256 unit length numbers for this stretch of speech, or None when there is too little speech or no model."""
    if not available() or speech_seconds(pcm) < MIN_SECONDS:
        return None
    s = _load()
    feats = fbank(pcm)
    if s is None or feats is None:
        return None
    try:
        v = s.run(None, {"feats": feats[None]})[0][0].astype(np.float64)
    except Exception:
        log.exception("voice embedding failed")
        return None
    return (v / (np.linalg.norm(v) or 1.0)).tolist()


def cosine(a: list[float], b: list[float]) -> float:
    x, y = np.asarray(a), np.asarray(b)
    return float(x @ y / ((np.linalg.norm(x) * np.linalg.norm(y)) or 1.0))
