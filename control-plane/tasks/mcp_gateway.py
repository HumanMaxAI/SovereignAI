"""Send authorized read-only operations to the operator's LiteLLM gateway."""

import asyncio
import os
import time

import httpx
from store import digest
from telemetry import export_call


async def invoke(store, token, task, resource, arguments):
    key = os.environ.get("L3_MCP_KEY")
    if not key:
        return {"outcome": "denied", "reason": "gateway_disabled"}
    decision = await asyncio.to_thread(
        store.run,
        token,
        "invoke",
        task=task,
        resource=resource,
        arguments=arguments,
        fingerprint=digest(digest(key)),
    )
    if decision["outcome"] != "allowed":
        return decision
    call_id = decision["call_id"]
    success = False
    started = time.time_ns()
    tick = time.monotonic_ns()
    try:
        async with httpx.AsyncClient(
            timeout=20, trust_env=False, follow_redirects=False
        ) as client:
            response = await client.post(
                os.environ.get("L3_MCP_BASE", "http://litellm:4000")
                + "/mcp-rest/tools/call",
                headers={
                    "Authorization": "Bearer " + key,
                    "x-litellm-trace-id": call_id,
                },
                json=decision["payload"],
            )
            response.raise_for_status()
            result = response.json()
            if (
                isinstance(result, dict)
                and result.get("isError", False) is False
                and isinstance(result.get("content"), list)
            ):
                success = True
                return {
                    "outcome": "succeeded",
                    "call_id": call_id,
                    "content": result["content"],
                }
    except (httpx.HTTPError, ValueError):
        pass
    finally:
        elapsed = time.monotonic_ns() - tick
        await asyncio.to_thread(
            store.finish_call, call_id, success, elapsed // 1_000_000
        )
        export_status = await export_call(call_id, started, elapsed, success)
        await asyncio.to_thread(store.report_export, call_id, export_status)
    return {"outcome": "failed", "reason": "gateway_error", "call_id": call_id}
