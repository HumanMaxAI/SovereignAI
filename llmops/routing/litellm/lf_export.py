"""Local Langfuse OTLP export. Only explicitly selected fields leave the gateway."""
import asyncio
import base64
from datetime import timezone
import hashlib
import json
import logging
import os
import time
from urllib.request import build_opener, ProxyHandler, Request
from uuid import uuid4

from litellm.integrations.custom_logger import CustomLogger


def api(path, payload=None):
    key = os.environ["LANGFUSE_PUBLIC_KEY"] + ":" + os.environ["LANGFUSE_SECRET_KEY"]
    headers = {"Authorization": "Basic " + base64.b64encode(key.encode()).decode(),
               "Content-Type": "application/json"}
    data = json.dumps(payload).encode() if payload else None
    req = Request("http://langfuse:3000/api/public/" + path, data, headers)
    with build_opener(ProxyHandler({})).open(req, timeout=4) as response:
        return json.loads(response.read() or b"{}")


def trace_id(response):
    return hashlib.sha256(response["id"].encode()).hexdigest()[:32]


def nanos(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return str(int(value.timestamp() * 1_000_000) * 1000)


def configured_model(response, kwargs):
    # Never copy arbitrary provider or caller text into observation attributes.
    known = {os.getenv("MODEL_NAME"), os.getenv("INFERENCE_MODEL")}
    for route in os.getenv("EXTRA_ROUTES", "").split(","):
        if route:
            known.update((os.getenv(route.upper() + "_MODEL"), os.getenv(route.upper() + "_ROUTE")))
    for value in (response.get("model"), kwargs.get("model")):
        if isinstance(value, str) and value and value in known:
            return value
    return "unknown"


def count(usage, key):
    value = usage.get(key)
    return value if type(value) is int and 0 <= value < 2**63 else 0


def span_payload(kwargs, response, start, end, failed):
    identifier = uuid4().hex if failed or not response.get("id") else trace_id(response)
    attrs = {"langfuse.observation.type": "generation"}
    if not failed:
        usage = response.get("usage") or {}
        attrs["langfuse.observation.model.name"] = configured_model(response, kwargs)
        attrs["langfuse.observation.usage_details"] = json.dumps({
            "input": count(usage, "prompt_tokens"), "output": count(usage, "completion_tokens")})
    span = {"traceId": identifier, "spanId": uuid4().hex[:16], "name": "LiteLLM",
            "kind": 3, "status": {"code": 2 if failed else 1},
            "startTimeUnixNano": nanos(start), "endTimeUnixNano": nanos(end),
            "attributes": [{"key": key, "value": {"stringValue": value}}
                           for key, value in attrs.items()]}
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "litellm"}}]},
        "scopeSpans": [{"scope": {"name": "sovereignai"}, "spans": [span]}]}]}


class LangfuseExport(CustomLogger):
    async def emit(self, kwargs, response, start, end, failed):
        try:
            payload = span_payload(kwargs, response, start, end, failed)
            result = await asyncio.to_thread(api, "otel/v1/traces", payload)
            if int(result.get("partialSuccess", {}).get("rejectedSpans", 0)):
                raise ValueError("Incomplete ingestion")
        except Exception as error:
            logging.warning("Langfuse export failed (%s)", type(error).__name__)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        await self.emit(kwargs, response_obj, start_time, end_time, False)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        await self.emit(kwargs, response_obj, start_time, end_time, True)


handler = LangfuseExport()


def diagnose_404(request):
    model = os.environ["MODEL_NAME"]
    try:
        status, body = request("http://127.0.0.1:4000", "/v1/models", os.environ["LITELLM_MASTER_KEY"])
        if status != 200:
            return f"LiteLLM /v1/models HTTP {status}"
        if model not in {entry["id"] for entry in json.loads(body)["data"]}:
            return f"LiteLLM route missing for {model}. Check MODEL_NAME and the loaded routes."
        backend = os.getenv("INFERENCE_MODEL", "")
        if backend.startswith("ollama_chat/"):
            target = backend.split("/", 1)[1]
            status, _ = request("http://inference:11434", "/api/show", payload={"model": target})
            if status == 404:
                return f"Ollama model {target} missing. Run ./llmops/stack.sh opc pull-chat"
            if status != 200:
                return f"Ollama /api/show HTTP {status}"
            return f"LiteLLM route and Ollama model {target} present. Check litellm and inference logs."
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"Model check failed ({type(exc).__name__})"
    return "Check the inference server model and API base."


def smoke():
    from smoke import request

    marker = uuid4().hex
    status, body = request("http://127.0.0.1:4000", "/v1/chat/completions",
                           os.environ["LITELLM_MASTER_KEY"],
                           {"model": os.environ["MODEL_NAME"], "max_tokens": 16,
                            "messages": [{"role": "user", "content": "Say OK. " + marker}]})
    if status == 404:
        raise SystemExit("Gateway HTTP 404: " + diagnose_404(request))
    if status != 200:
        raise SystemExit(f"Gateway HTTP {status}")
    identifier = trace_id(json.loads(body))
    for _ in range(30):
        time.sleep(2)
        observations = api("v2/observations?traceId=" + identifier +
                           "&fields=core,basic,io,usage,model")["data"]
        if marker in json.dumps(observations) or any(
            item.get("input") or item.get("output") for item in observations
        ):
            raise SystemExit("Unexpected message content in Langfuse")
        if any(item["traceId"] == identifier and item["type"] == "GENERATION" and item.get("model")
               and (item.get("usageDetails") or {}).get("input", 0) > 0 for item in observations):
            print("PASS: gateway to Langfuse", identifier)
            return
    raise SystemExit("No matching Langfuse generation with token counts within polling window")


if __name__ == "__main__":
    smoke()
