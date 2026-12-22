"""LiteLLM OSS chat policy. Grant plaintext only for a verified Agent on a private route."""

import os

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.guardrails.guardrail_hooks.litellm_content_filter import (
    ContentFilterGuardrail,
)
from litellm.types.guardrails import ContentFilterPattern

PATTERNS = {
    "cn_id": r"(?<![0-9])[1-9][0-9]{5}(?:19|20)[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])[0-9]{3}[0-9X](?![0-9])",
    "card": r"(?<![0-9])(?:[0-9][ -]?){15}[0-9](?![0-9])",
    "cn_mobile": r"(?<![0-9])(?:\+?86[ -]?)?1[3-9][0-9][ -]?[0-9]{4}[ -]?[0-9]{4}(?![0-9])",
    "email": r"[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,63}",
}


def entries(name):
    return frozenset(x.strip() for x in os.getenv(name, "").split(",") if x.strip())


AGENTS = entries("CUSTOMER_PLAINTEXT_AGENTS")
INTERNAL = entries("CUSTOMER_INTERNAL_BASES")


def allowed(auth, data):
    if getattr(auth, "agent_id", None) not in AGENTS or not data.get("model"):
        return False
    from litellm.proxy.proxy_server import llm_router

    if llm_router is None or getattr(llm_router, "default_fallbacks", None):
        return False
    # Mask before the first attempt if the route can fail over.
    for key in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        for rule in getattr(llm_router, key, None) or []:
            if not isinstance(rule, dict) or "*" in rule or data["model"] in rule:
                return False
    routes = llm_router.get_model_list(model_name=data["model"]) or []
    return bool(routes) and all(
        r["litellm_params"].get("api_base") in INTERNAL for r in routes
    )


class CustomerPolicy(CustomLogger):
    enforces_request_content = True

    def __init__(self):
        super().__init__()
        self.mask = ContentFilterGuardrail(
            guardrail_name="customer-fields",
            patterns=[
                ContentFilterPattern(
                    pattern_type="regex", name=name, pattern=pattern, action="MASK"
                )
                for name, pattern in PATTERNS.items()
            ],
        )

    async def filter_messages(self, data):
        fields = []
        for msg in data.get("messages") or []:
            content = msg.get("content")
            if isinstance(content, str):
                fields.append((msg, "content"))
            elif isinstance(content, list):
                fields.extend(
                    (part, "text")
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
        if fields:
            result = await self.mask.apply_guardrail(
                {"texts": [obj[k] for obj, k in fields]}, data, "request"
            )
            for (obj, k), value in zip(fields, result["texts"], strict=True):
                obj[k] = value

    async def async_pre_call_hook(
        self, user_api_key_dict, cache, data, call_type, **kwargs
    ):
        if not data.get("messages"):
            return
        # The native trace requirement can depend on the in-memory Agent registry.
        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        if (
            getattr(user_api_key_dict, "agent_id", None)
            and not headers.get("x-litellm-trace-id", "").strip()
        ):
            raise HTTPException(400, "Agent requests require x-litellm-trace-id")
        # Attribute chat usage to the authenticated key, even on unbound requests.
        data.pop("agent_id", None)
        for field in ("metadata", "litellm_metadata"):
            if isinstance(data.get(field), dict):
                data[field]["agent_id"] = getattr(user_api_key_dict, "agent_id", None)
        if any(
            k in data
            for k in (
                "api_base",
                "base_url",
                "fallbacks",
                "context_window_fallbacks",
                "content_policy_fallbacks",
                "default_fallbacks",
                "api_key",
                "custom_llm_provider",
                "model_list",
            )
        ):
            raise HTTPException(400, "Use a gateway-managed model endpoint")
        if not allowed(user_api_key_dict, data):
            await self.filter_messages(data)
        return data

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        # Recheck every attempt after routing, including fallbacks.
        if kwargs.get("messages") and kwargs.get("api_base") not in INTERNAL:
            await self.filter_messages(kwargs)
        return kwargs

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        if allowed(user_api_key_dict, data):
            return response
        for choice in getattr(response, "choices", []) or []:
            msg = getattr(choice, "message", None)
            if msg and isinstance(msg.content, str):
                result = await self.mask.apply_guardrail(
                    {"texts": [msg.content]}, data, "response"
                )
                msg.content = result["texts"][0]
        return response

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict, response, request_data
    ):
        if not allowed(user_api_key_dict, request_data):
            response = self.mask.async_post_call_streaming_iterator_hook(
                user_api_key_dict, response, request_data
            )
        async for item in response:
            yield item


handler = CustomerPolicy()
