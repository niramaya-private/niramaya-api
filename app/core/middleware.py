"""Pure ASGI middleware: request id on every response, and one access log line per request."""
import hashlib
import logging
import re
import time
import uuid

from app.core.context import request_id_var

log = logging.getLogger("niramaya.access")
_VALID = re.compile(r"^[A-Za-z0-9._\-]{8,64}$")


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = incoming if _VALID.match(incoming) else uuid.uuid4().hex
        request_id_var.set(rid)
        start = time.perf_counter()
        status = {"code": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"]
                headers.append((b"x-request-id", rid.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if scope["type"] == "http":
                ms = (time.perf_counter() - start) * 1000
                log.info("%s %s -> %s %.0fms", scope["method"], scope["path"], status["code"], ms)


class DeviceBodyMiddleware:
    """Hashes the request body of /api/hardware/* so the HMAC check can cover it, then replays the body."""
    MAX = 3 * 1024 * 1024

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/hardware/"):
            return await self.app(scope, receive, send)
        chunks, size = [], 0
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            body = msg.get("body", b"")
            size += len(body)
            if size > self.MAX:
                from fastapi.responses import JSONResponse

                from app.core.errors import error_body
                resp = JSONResponse(error_body("PAYLOAD_TOO_LARGE", "That upload is too large."), status_code=413)
                return await resp(scope, receive, send)
            chunks.append(body)
            if not msg.get("more_body"):
                break
        data = b"".join(chunks)
        scope["niramaya_body_sha256"] = hashlib.sha256(data).hexdigest()
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
