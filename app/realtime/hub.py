"""In-process WebSocket hub. Fine for one API process (the demo host); use Redis pub/sub to scale out."""
import logging
import uuid
from collections import deque
from datetime import UTC, datetime

from fastapi import WebSocket

log = logging.getLogger("niramaya.ws")
BUFFER = 100


class Hub:
    def __init__(self):
        self.conns: dict[uuid.UUID, set[WebSocket]] = {}
        self.seq: dict[uuid.UUID, int] = {}
        self.buffer: dict[uuid.UUID, deque] = {}

    def connected(self, user_id: uuid.UUID) -> int:
        return len(self.conns.get(user_id, ()))

    async def connect(self, user_id: uuid.UUID, ws: WebSocket, after_seq: int | None) -> None:
        self.conns.setdefault(user_id, set()).add(ws)
        if after_seq is not None:  # replay what the client missed while reconnecting
            for frame in list(self.buffer.get(user_id, ())):
                if frame["seq"] > after_seq:
                    await ws.send_json(frame)

    def disconnect(self, user_id: uuid.UUID, ws: WebSocket) -> None:
        s = self.conns.get(user_id)
        if s:
            s.discard(ws)
            if not s:
                self.conns.pop(user_id, None)

    async def publish(self, user_id: uuid.UUID, type_: str, data: dict) -> int:
        """Send to every open socket of the user and keep the frame for replay. Returns sockets reached."""
        self.seq[user_id] = self.seq.get(user_id, 0) + 1
        frame = {"seq": self.seq[user_id], "type": type_, "data": data, "ts": datetime.now(UTC).isoformat()}
        self.buffer.setdefault(user_id, deque(maxlen=BUFFER)).append(frame)
        reached = 0
        for ws in list(self.conns.get(user_id, ())):
            try:
                await ws.send_json(frame)
                reached += 1
            except Exception:
                self.disconnect(user_id, ws)
        return reached


hub = Hub()
