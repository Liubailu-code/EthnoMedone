import logging
import re
import time
import uuid

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from app.logging_setup import request_id


class LocalHeadersMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        supplied_id = Headers(scope=scope).get("x-request-id", "")
        identifier = supplied_id if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", supplied_id) else uuid.uuid4().hex
        token = request_id.set(identifier)
        status = 500
        started = time.perf_counter()

        async def track_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = identifier
            await send(message)

        try:
            await self._http(scope, receive, track_status)
        finally:
            logging.getLogger("app.http").info(
                "http_request",
                extra={
                    "fields": {
                        "method": scope["method"],
                        "route": getattr(scope.get("route"), "path", None),
                        "status": status,
                        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                    }
                },
            )
            request_id.reset(token)

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "same-origin"
                if path not in ("/docs", "/redoc", "/docs/oauth2-redirect"):
                    headers["Content-Security-Policy"] = (
                        "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data: blob:; "
                        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
                    )
            await send(message)

        max_body = 131_072 if scope["method"] == "POST" and path in {"/api/retrieve", "/api/research"} else 16_384
        lengths = Headers(scope=scope).getlist("content-length")
        if lengths:
            length = lengths[0]
            if len(lengths) != 1 or not length.isascii() or not length.isdecimal():
                await JSONResponse({"detail": "Invalid content length"}, 400)(scope, receive, send_with_headers)
                return
            length = length.lstrip("0") or "0"
            if len(length) > len(str(max_body)) or int(length) > max_body:
                await JSONResponse({"detail": "Request body too large"}, 413)(scope, receive, send_with_headers)
                return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > max_body:
                await JSONResponse({"detail": "Request body too large"}, 413)(scope, receive, send_with_headers)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        buffered = bytes(body)

        async def receive_body():
            nonlocal buffered
            if buffered is None:
                return await receive()
            message = {"type": "http.request", "body": buffered, "more_body": False}
            buffered = None
            return message

        await self.app(scope, receive_body, send_with_headers)
