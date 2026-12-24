"""
Request body size caps, enforced before FastAPI reads a byte of the body.

FastAPI parses JSON and multipart bodies before any dependency (including the
token check) runs, so without a cap any caller can make the service spool or
hold a body as large as the ingress allows. Two limits:

- artifact uploads (POST under /api/v1/artifacts): 1 GiB of file plus room for
  the multipart envelope (MAX_UPLOAD_BODY_BYTES);
- everything else: 32 MiB (MAX_REQUEST_BODY_BYTES), far above the largest
  legitimate JSON body (a textbook's passages, a guide's guidelines).

A declared Content-Length over the cap is answered 413 at once; a chunked
body is counted as it streams and cut off with a 413 when it crosses the cap.
"""

from __future__ import annotations

import json
import os

from exceptions import APIException

ONE_MIB = 1024 * 1024
DEFAULT_LIMIT = int(os.getenv("MAX_REQUEST_BODY_BYTES", 32 * ONE_MIB))
UPLOAD_LIMIT = int(os.getenv("MAX_UPLOAD_BODY_BYTES", 1024 * ONE_MIB + ONE_MIB))
UPLOAD_PATH = "/api/v1/artifacts"


class PayloadTooLarge(APIException):
    """Raised from inside the body stream. FastAPI re-raises HTTP exceptions
    met while parsing a body untouched, so the app's handler answers 413; the
    middleware answers itself if nothing has been sent yet."""

    def __init__(self, limit: int):
        super().__init__(
            status_code=413,
            detail=f"Request body exceeds {limit} bytes.",
            code="request/too_large",
            extra={"title": "PayloadTooLarge"},
        )


class BodySizeLimitMiddleware:
    def __init__(
        self,
        app,
        *,
        default_limit: int = DEFAULT_LIMIT,
        upload_limit: int = UPLOAD_LIMIT,
        upload_path: str = UPLOAD_PATH,
    ):
        self.app = app
        self.default_limit = default_limit
        self.upload_limit = upload_limit
        self.upload_path = upload_path

    def limit_for(self, method: str, path: str) -> int:
        if method == "POST" and self.upload_path in path:
            return self.upload_limit
        return self.default_limit

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        limit = self.limit_for(scope.get("method", ""), scope.get("path", ""))
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > limit:
                    await self._reject(send, limit)
                    return

        received = 0
        started = False

        async def counted_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    raise PayloadTooLarge(limit)
            return message

        async def tracked_send(message):
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, tracked_send)
        except PayloadTooLarge:
            if not started:
                await self._reject(send, limit)

    @staticmethod
    async def _reject(send, limit: int) -> None:
        body = json.dumps(
            {
                "success": False,
                "error": {
                    "title": "PayloadTooLarge",
                    "detail": f"Request body exceeds {limit} bytes.",
                    "code": "request/too_large",
                },
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
