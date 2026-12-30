"""Metadata-only OTLP. Never pass request, response or exception objects here."""

import asyncio
import json
from uuid import uuid4

import httpx

from langfuse_config import load_config


# Hardcoded target inside the temporary network: L3 resolves "langfuse" to the
# POST-only forwarding container, never to the real Langfuse instance directly.
LANGFUSE_OTLP_URL = "http://langfuse:3000/api/public/otel/v1/traces"
# Total wall-clock limit for one export (connect, send, read and parse).
EXPORT_TOTAL_TIMEOUT_SECONDS = 5.0
EXPORT_HTTP_TIMEOUT_SECONDS = 2.0
# The proxy cannot limit a chunked response, so the reader does.
MAX_RESPONSE_BYTES = 64 * 1024


def validate_config():
    """Validate Langfuse settings at L3 startup; returns None or (public, secret)."""
    return load_config()


def _payload(call_id, started_ns, elapsed_ns, success):
    span = {
        "traceId": call_id,
        "spanId": uuid4().hex[:16],
        "name": "l3.mcp.call",
        "kind": 3,
        "startTimeUnixNano": str(started_ns),
        "endTimeUnixNano": str(started_ns + elapsed_ns),
        "status": {"code": 1 if success else 2},
        "attributes": [
            {"key": "langfuse.observation.type", "value": {"stringValue": "tool"}}
        ],
    }
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {
                            "key": "service.name",
                            "value": {"stringValue": "sovereign-l3"},
                        }
                    ]
                },
                "scopeSpans": [{"scope": {"name": "sovereignai"}, "spans": [span]}],
            }
        ]
    }


async def _send(public, secret, body):
    # follow_redirects=False and trust_env=False preserve the no-redirect,
    # no-system-proxy behavior. The enclosing wait_for enforces the real
    # overall deadline rather than only per-operation httpx timeouts.
    async with httpx.AsyncClient(
        timeout=EXPORT_HTTP_TIMEOUT_SECONDS,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        async with client.stream(
            "POST",
            LANGFUSE_OTLP_URL,
            auth=(public, secret),
            json=body,
            headers={"Accept-Encoding": "identity"},
        ) as response:
            response.raise_for_status()
            content = b""
            # Raw bytes: a compressed answer is not expanded, it just fails to parse.
            async for chunk in response.aiter_raw():
                content += chunk
                if len(content) > MAX_RESPONSE_BYTES:
                    return "failed"
        result = json.loads(content) if content else {}
        if int(result.get("partialSuccess", {}).get("rejectedSpans", 0)):
            return "rejected"
        return "accepted"


async def export_call(call_id, started_ns, elapsed_ns, success):
    try:
        config = load_config()
        if config is None:
            return "disabled"
        public, secret = config
        body = _payload(call_id, started_ns, elapsed_ns, success)
        return await asyncio.wait_for(
            _send(public, secret, body), timeout=EXPORT_TOTAL_TIMEOUT_SECONDS
        )
    except Exception:
        # Timeouts, connection errors, malformed responses and runtime config
        # errors all collapse to "failed". CancelledError is a BaseException and
        # intentionally propagates instead of being swallowed.
        return "failed"
