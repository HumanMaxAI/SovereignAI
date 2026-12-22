"""Synthetic credentials for the isolated guardrails check only."""

from fastapi import HTTPException
from litellm.proxy._types import UserAPIKeyAuth


async def authenticate(request, api_key):
    agents = {"sk-support": "support", "sk-other": "other", "sk-unbound": None}
    if api_key not in agents:
        raise HTTPException(401, "Invalid probe credential")
    return UserAPIKeyAuth(api_key=api_key, agent_id=agents[api_key])
