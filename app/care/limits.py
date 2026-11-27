"""Small in memory rate limiter, one bucket per user and name. Same approach as the assistant routes."""
import time
from collections import defaultdict, deque

from app.core.errors import RateLimited

_hits: dict = defaultdict(deque)


def hit(user_id, bucket: str, limit: int, code: str, window: int = 60) -> None:
    now, q = time.monotonic(), _hits[(user_id, bucket)]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        raise RateLimited(code, "Too many requests. Wait a moment and try again.", int(window - (now - q[0])) + 1)
    q.append(now)
