"""Request-body limits and client-error handling for the local L3 service."""

import asyncio
import json
from collections import Counter

MAX_API_BODY_BYTES = 64 * 1024
MAX_MCP_BODY_BYTES = 1024 * 1024
MAX_BODY_BYTES = MAX_API_BODY_BYTES
MAX_JSON_DEPTH = 128
# The edge hands over a request once about 8 KB of its body arrived, so the rest
# is read while the request holds one of the edge's connections to L3. Without
# these two limits one valid credential could keep all of them.
BODY_READ_SECONDS = 10
MAX_BODY_READS_PER_CREDENTIAL = 16
CONTROL_PATHS = frozenset({"/v1/revoke", "/v1/disable"})


class InvalidJSON(Exception):
    pass


def check_json_depth(data, max_depth=MAX_JSON_DEPTH):
    """Reject deeply nested JSON before the C parser can exhaust its stack."""
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidJSON from None
    else:
        text = data
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                raise InvalidJSON
        elif char in "]}":
            depth -= 1


def parse_json(data):
    """Parse JSON bytes, mapping nesting and decoding failures to a 400 error."""
    check_json_depth(data)
    try:
        return json.loads(data)
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise InvalidJSON from None


def _inspect_body(data, parse):
    check_json_depth(data)
    if not parse:
        return None
    try:
        return json.loads(data)
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise InvalidJSON from None


class _BodyTooLarge(Exception):
    pass


async def _read_body(receive, limit):
    """The whole body, or None when the client went away."""
    chunks = []
    total = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        if message["type"] != "http.request":
            continue
        chunk = message.get("body", b"")
        total += len(chunk)
        if total > limit:
            raise _BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


class BodyLimitMiddleware:
    """Buffer authenticated request bodies up to a per-route cap and replay them."""

    def __init__(
        self,
        app,
        max_body_bytes=MAX_API_BODY_BYTES,
        max_mcp_body_bytes=MAX_MCP_BODY_BYTES,
        json_validator=None,
        executor=None,
        read_seconds=BODY_READ_SECONDS,
        max_reads=MAX_BODY_READS_PER_CREDENTIAL,
    ):
        self.app = app
        self.read_seconds = read_seconds
        self.max_reads = max_reads
        self.reads = Counter()
        self.max_body_bytes = max_body_bytes
        self.max_mcp_body_bytes = max_mcp_body_bytes
        self.json_validator = json_validator
        self.executor = executor

    @staticmethod
    async def _respond(send, status, payload):
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(payload)).encode()),
                    # The body may be unread, so the connection cannot be reused.
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        method = scope.get("method", "")
        limit = (
            self.max_mcp_body_bytes
            if path.startswith("/mcp")
            else self.max_body_bytes
        )
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                length = int(content_length)
            except ValueError:
                return await self._respond(send, 400, b'{"outcome":"invalid"}')
            if length > limit:
                return await self._respond(
                    send, 413, b'{"outcome":"payload_too_large"}'
                )
        # A revoke or disable is never refused for this: the edge passes it on
        # only once its whole (small) body has arrived.
        reader = None if path in CONTROL_PATHS else headers.get(b"authorization")
        if reader is not None:
            if self.reads[reader] >= self.max_reads:
                return await self._respond(send, 429, b'{"outcome":"too_many_uploads"}')
            self.reads[reader] += 1
        try:
            async with asyncio.timeout(self.read_seconds):
                body = await _read_body(receive, limit)
        except TimeoutError:
            return await self._respond(send, 408, b'{"outcome":"body_timeout"}')
        except _BodyTooLarge:
            return await self._respond(send, 413, b'{"outcome":"payload_too_large"}')
        finally:
            if reader is not None:
                self.reads[reader] -= 1
                if not self.reads[reader]:
                    del self.reads[reader]
        if body is None:
            return
        is_mcp_post = path == "/mcp" and method == "POST"
        if is_mcp_post or b"[" in body or b"{" in body:
            executor = self.executor
            if callable(executor):
                executor = executor(path)
            try:
                if executor is None:
                    parsed = await asyncio.to_thread(
                        _inspect_body, body, is_mcp_post
                    )
                else:
                    loop = asyncio.get_running_loop()
                    parsed = await loop.run_in_executor(
                        executor, _inspect_body, body, is_mcp_post
                    )
            except InvalidJSON:
                return await self._respond(send, 400, b'{"outcome":"invalid"}')
            if is_mcp_post and self.json_validator is not None:
                try:
                    self.json_validator(parsed)
                except (
                    ValueError,
                    KeyError,
                    AttributeError,
                    TypeError,
                    RecursionError,
                ):
                    return await self._respond(send, 400, b'{"outcome":"invalid"}')
        delivered = False

        async def replay_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        await self.app(scope, replay_receive, send)
