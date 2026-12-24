"""
Request body size caps, enforced before FastAPI reads a byte of the body.

FastAPI parses JSON and multipart bodies before any dependency (including the
token check) runs, so without a cap any caller can make the service spool or
hold a body as large as the ingress allows. Two limits:

- the two multipart upload routes, POST /api/v1/artifacts/upload and
  POST /api/v1/artifacts/{id}/versions: 1 GiB of file plus room for the
  multipart envelope (MAX_UPLOAD_BODY_BYTES). They also need an
  `Authorization: Bearer` header before a byte is read, so an anonymous caller
  cannot make the pod spool a gigabyte to disk only to be refused afterwards;
- every other route, including the JSON routes under /api/v1/artifacts:
  32 MiB (MAX_REQUEST_BODY_BYTES), far above the largest legitimate JSON body
  (a textbook's passages, a guide's guidelines).

A declared Content-Length over the cap is answered 413 at once; a chunked
body is counted as it streams and cut off with a 413 when it crosses the cap.
"""

from __future__ import annotations

import json
import os
import re

from exceptions import APIException

ONE_MIB = 1024 * 1024
DEFAULT_LIMIT = int(os.getenv("MAX_REQUEST_BODY_BYTES", 32 * ONE_MIB))
UPLOAD_LIMIT = int(os.getenv("MAX_UPLOAD_BODY_BYTES", 1024 * ONE_MIB + ONE_MIB))
# Exactly the multipart upload routes (any context-path prefix).
UPLOAD_ROUTES = re.compile(r"/api/v1/artifacts/(upload|[^/]+/versions)/?$")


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
    ):
        self.app = app
        self.default_limit = default_limit
        self.upload_limit = upload_limit

    @staticmethod
    def is_upload(method: str, path: str) -> bool:
        return method == "POST" and UPLOAD_ROUTES.search(path or "") is not None

    def limit_for(self, method: str, path: str) -> int:
        return self.upload_limit if self.is_upload(method, path) else self.default_limit

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method, path = scope.get("method", ""), scope.get("path", "")
        limit = self.limit_for(method, path)
        headers = scope.get("headers") or []
        if self.is_upload(method, path) and not any(
            name == b"authorization" and value[:7].lower() == b"bearer "
            for name, value in headers
        ):
            await self._reject(send, 401, "Bearer token is missing", "auth/unauthenticated", "AuthenticationError")
            return
        for name, value in headers:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > limit:
                    await self._reject_too_large(send, limit)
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
                await self._reject_too_large(send, limit)

    @classmethod
    async def _reject_too_large(cls, send, limit: int) -> None:
        await cls._reject(
            send, 413, f"Request body exceeds {limit} bytes.", "request/too_large", "PayloadTooLarge"
        )

    @staticmethod
    async def _reject(send, status: int, detail: str, code: str, title: str) -> None:
        body = json.dumps(
            {"success": False, "error": {"title": title, "detail": detail, "code": code}}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
