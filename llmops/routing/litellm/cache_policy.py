"""Restrict LiteLLM response caching to scoped, ordinary chat and embedding requests."""
import hashlib
import json
import os

from litellm.integrations.custom_logger import CustomLogger


def cache_options(data, auth, call_type):
    call_type = {"aembedding": "embedding", "acompletion": "completion"}.get(call_type, call_type)
    bypass = {"no-cache": True, "no-store": True}
    credential = getattr(auth, "api_key", None)
    if os.getenv("RESPONSE_CACHE_ENABLED", "false").lower() != "true":
        return bypass
    if not credential or call_type not in ("completion", "embedding"):
        return bypass
    metadata = data.get("metadata") or {}
    headers = (data.get("proxy_server_request") or {}).get("headers") or {}
    control = headers.get("cache-control", "").lower()
    options = data.get("cache") or {}
    if (any(flag in control for flag in ("no-cache", "no-store", "private"))
            or options.get("no-store") or options.get("no-cache")
            or options.get("use-cache") is False or data.get("caching") is False
            or metadata.get("sensitive") or data.get("stream")
            or any(data.get(k) for k in ("tools", "tool_choice", "functions", "function_call", "mcp_servers"))):
        return bypass
    for msg in data.get("messages") or []:
        if (msg.get("role") in ("tool", "function") or msg.get("tool_calls")
                or msg.get("function_call") or not isinstance(msg.get("content"), str)):
            return bypass
    ttl = int(os.environ["EMBEDDING_CACHE_TTL" if call_type == "embedding" else "CHAT_CACHE_TTL"])
    if ttl <= 0:
        return bypass
    # Do not trust caller-provided namespaces or cache keys.
    scope = [credential, getattr(auth, "team_id", None), getattr(auth, "user_id", None),
             data.get("user"), call_type, data.get("model"), data.get("think")]
    digest = hashlib.sha256(json.dumps(scope, default=str).encode()).hexdigest()
    return {"use-cache": True, "namespace": "sovereign-v1-" + digest, "ttl": ttl}


class ResponsePolicy(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type, **kwargs):
        data.pop("cache_key", None)
        data.pop("preset_cache_key", None)
        data["cache"] = cache_options(data, user_api_key_dict, call_type)
        return data


handler = ResponsePolicy()
