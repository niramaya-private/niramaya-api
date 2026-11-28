"""One error type with stable codes, and handlers that turn every failure into the envelope."""
import logging
import socket

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.context import request_id_var

log = logging.getLogger("niramaya.errors")


class AppError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, code: str | None = None, message: str = "Something went wrong.",
                 details: dict | list | None = None, headers: dict | None = None, status: int | None = None):
        super().__init__(message)
        if code:
            self.code = code
        if status:
            self.status = status
        self.message = message
        self.details = details
        self.headers = headers or {}


class ValidationError(AppError):
    status = 422
    code = "VALIDATION_ERROR"


class Unauthorized(AppError):
    status = 401
    code = "AUTH_REQUIRED"

    def __init__(self, code=None, message="Sign in to continue.", details=None):
        super().__init__(code, message, details, headers={"WWW-Authenticate": "Bearer"})


class Forbidden(AppError):
    status = 403
    code = "FORBIDDEN"


class NotFound(AppError):
    status = 404
    code = "NOT_FOUND"


class Conflict(AppError):
    status = 409
    code = "CONFLICT"


class RateLimited(AppError):
    status = 429
    code = "RATE_LIMITED"

    def __init__(self, code=None, message="Too many attempts. Try again later.", retry_after: int | None = None,
                 details=None):
        headers = {"Retry-After": str(retry_after)} if retry_after else {}
        d = dict(details or {})
        if retry_after:
            d["retry_after_s"] = retry_after
        super().__init__(code, message, d or None, headers)


class DependencyUnavailable(AppError):
    status = 503
    code = "DEPENDENCY_UNAVAILABLE"


_UNAVAILABLE = (ConnectionError, socket.gaierror, TimeoutError,
                asyncpg.exceptions.PostgresConnectionError, asyncpg.exceptions.CannotConnectNowError)


def is_unavailable(exc: BaseException | None) -> bool:
    """True when the failure means a backing service cannot be reached, looking through the cause chain."""
    for _ in range(5):
        if exc is None:
            return False
        if isinstance(exc, _UNAVAILABLE):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def error_body(code: str, message: str, details=None) -> dict:
    err = {"code": code, "message": message}
    if details:
        err["details"] = details
    return {"data": None, "error": err, "meta": {"request_id": request_id_var.get()}}


def _resp(status: int, code: str, message: str, details=None, headers: dict | None = None) -> JSONResponse:
    h = dict(headers or {})
    rid = request_id_var.get()
    if rid:
        h["X-Request-Id"] = rid
    return JSONResponse(error_body(code, message, details), status_code=status, headers=h)


_HTTP_CODES = {
    400: "BAD_REQUEST", 401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED", 409: "CONFLICT", 413: "PAYLOAD_TOO_LARGE", 415: "UNSUPPORTED_MEDIA_TYPE",
    429: "RATE_LIMITED",
}


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        if exc.status >= 500:
            log.error("app error %s %s: %s", request.method, request.url.path, exc.code)
        return _resp(exc.status, exc.code, exc.message, exc.details, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        if any(e.get("type") == "json_invalid" for e in errors):
            return _resp(400, "INVALID_JSON", "The request body is not valid JSON.")
        details = [
            {"field": ".".join(str(p) for p in e["loc"][1:]) or str(e["loc"][0]),
             "message": e["msg"], "type": e["type"]}
            for e in errors
        ]
        return _resp(422, "VALIDATION_ERROR", "Some fields are missing or invalid.", details)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = _HTTP_CODES.get(exc.status_code, "HTTP_ERROR")
        message = {404: "That endpoint does not exist.", 405: "That method is not allowed here."}.get(
            exc.status_code, str(exc.detail))
        return _resp(exc.status_code, code, message, headers=getattr(exc, "headers", None))

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def _db_down(request: Request, exc: SQLAlchemyError):
        log.error("database unavailable on %s %s: %s", request.method, request.url.path, type(exc).__name__)
        return _resp(503, "DATABASE_UNAVAILABLE", "The database is unavailable. Try again shortly.",
                     headers={"Retry-After": "5"})

    @app.exception_handler(SQLAlchemyError)
    async def _db_error(request: Request, exc: SQLAlchemyError):
        log.exception("database error on %s %s", request.method, request.url.path)
        return _resp(500, "INTERNAL_ERROR", "Something went wrong on our side.")

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        if is_unavailable(exc):
            log.error("dependency unavailable on %s %s: %s", request.method, request.url.path, type(exc).__name__)
            return _resp(503, "DEPENDENCY_UNAVAILABLE", "A required service is unavailable. Try again shortly.",
                         headers={"Retry-After": "5"})
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return _resp(500, "INTERNAL_ERROR", "Something went wrong on our side.")
