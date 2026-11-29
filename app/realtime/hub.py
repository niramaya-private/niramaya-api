"""In-process WebSocket hub, one per API process (the demo host runs one). Use Redis pub/sub to scale out.

Frames are {seq, type, data, ts}. Each user has their own seq counter and a bounded replay buffer, so a client that
reconnects with ?after_seq=n gets what it missed. Frames only ever go to the sockets of the user they were published for."""
import asyncio
import logging
import uuid
from collections import deque
from datetime import UTC, datetime

from fastapi import WebSocket

log = logging.getLogger("niramaya.ws")
BUFFER = 100        # frames kept per user for replay
MAX_SOCKETS = 6     # open sockets per user (phone, tablet, a few tabs); the oldest is closed past this
SEND_TIMEOUT = 2.0  # a stuck client must not hold up the others


class Hub:
    def __init__(self):
        self.conns: dict[uuid.UUID, list[WebSocket]] = {}
        self.seq: dict[uuid.UUID, int] = {}
        self.buffer: dict[uuid.UUID, deque] = {}

    def connected(self, user_id: uuid.UUID) -> int:
        return len(self.conns.get(user_id, ()))

    async def connect(self, user_id: uuid.UUID, ws: WebSocket, after_seq: int | None) -> bool:
        """Register the socket and replay what it missed. Returns True when the client must refetch instead:
        it asked to resume but the server restarted or the gap is older than the buffer."""
        conns = self.conns.setdefault(user_id, [])
        conns.append(ws)
        while len(conns) > MAX_SOCKETS:
            old = conns.pop(0)
            try:
                await old.close(code=4408, reason="too_many_connections")
            except Exception:
                pass
        if after_seq is None:
            return False
        frames = list(self.buffer.get(user_id, ()))
        cur = self.seq.get(user_id, 0)
        resync = after_seq > cur or (bool(frames) and frames[0]["seq"] > after_seq + 1) or (not frames and cur > after_seq)
        for frame in frames:
            if frame["seq"] > after_seq:
                await ws.send_json(frame)
        return resync

    def disconnect(self, user_id: uuid.UUID, ws: WebSocket) -> None:
        s = self.conns.get(user_id)
        if s and ws in s:
            s.remove(ws)
        if s is not None and not s:
            self.conns.pop(user_id, None)

    async def _send(self, user_id: uuid.UUID, ws: WebSocket, frame: dict) -> bool:
        try:
            await asyncio.wait_for(ws.send_json(frame), SEND_TIMEOUT)
            return True
        except Exception:
            self.disconnect(user_id, ws)
            return False

    async def publish(self, user_id: uuid.UUID, type_: str, data: dict) -> int:
        """Send to every open socket of the user and keep the frame for replay. Returns sockets reached."""
        self.seq[user_id] = self.seq.get(user_id, 0) + 1
        frame = {"seq": self.seq[user_id], "type": type_, "data": data, "ts": datetime.now(UTC).isoformat()}
        self.buffer.setdefault(user_id, deque(maxlen=BUFFER)).append(frame)
        results = await asyncio.gather(*(self._send(user_id, ws, frame) for ws in list(self.conns.get(user_id, ()))))
        return sum(1 for r in results if r)


hub = Hub()
