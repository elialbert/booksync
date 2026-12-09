"""Bound ordinary bodies before framework JSON/form parsing allocates memory."""

import re

from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from booksync.errors import ApiError, problem_response


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._streaming_upload(scope):
            await self.app(scope, receive, send)
            return

        lengths = Headers(scope=scope).getlist("content-length")
        if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0])):
            await problem_response(
                ApiError(400, "bad_request", "Bad request", "Invalid Content-Length.")
            )(scope, receive, send)
            return
        # Compare decimal strings so an attacker cannot force a huge int parse.
        length = (lengths[0].lstrip("0") or "0") if lengths else "0"
        bound = str(self.max_bytes)
        oversized = len(length) > len(bound) or (
            len(length) == len(bound) and length > bound
        )
        body = bytearray()
        if not oversized:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    # Starlette treats this quietly; returning without a response
                    # made BaseHTTPMiddleware log "No response returned".
                    raise ClientDisconnect()
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > self.max_bytes:
                    oversized = True
                    break
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
        if oversized:
            await problem_response(
                ApiError(
                    413,
                    "payload_too_large",
                    "Payload too large",
                    "Request body too large.",
                )
            )(scope, receive, send)
            return

        # A bounded buffer ensures even handlers that ignore their body cannot
        # bypass the limit. Never drain an oversized request's remaining bytes.
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    def _streaming_upload(scope: Scope) -> bool:
        # These endpoints authenticate before reading and enforce their own
        # file/chunk and multipart overhead bounds while streaming to disk.
        method, path = scope["method"], scope["path"]
        return (method == "POST" and path in {"/v1/books", "/web/books/upload"}) or (
            method == "PATCH" and re.fullmatch(r"/v1/uploads/[^/]+", path) is not None
        )
