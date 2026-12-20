"""A2A 0.3 synchronous test agent. No caller-controlled data goes to MCP servers."""

import json
import os
import re
from datetime import datetime
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from spec import card, tools

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
aid = os.environ["AGENT_ID"]


async def check(trace):
    headers = {
        "Authorization": "Bearer " + os.environ["AGENT_KEY"],
        "x-litellm-trace-id": trace,
    }
    async with httpx.AsyncClient(
        base_url="http://litellm:4000/mcp-rest/tools/",
        headers=headers,
        timeout=35,
        trust_env=False,
    ) as client:
        response = await client.get("list")
        response.raise_for_status()
        visible = {
            (t["mcp_info"]["server_name"], t["name"]): t["mcp_info"]["server_id"]
            for t in response.json()["tools"]
        }
        expected = {(server, tool) for server, names in tools.items() for tool in names}
        if set(visible) != expected:
            raise ValueError("Unexpected tool scope")

        async def call(server, tool, **args):
            res = await client.post(
                "call",
                json={
                    "server_id": visible[server, tool],
                    "name": tool,
                    "arguments": args,
                },
            )
            res.raise_for_status()
            body = res.json()
            if body.get("isError"):
                raise ValueError("MCP error")
            print(
                json.dumps(
                    {
                        "agent": aid,
                        "trace": trace,
                        "server": server,
                        "tool": tool,
                        "status": res.status_code,
                    }
                ),
                flush=True,
            )
            return body["content"][0]["text"]

        utc = await call("clock", "utc_time")
        datetime.fromisoformat(utc)
        weather = json.loads(
            await call("weather", "current_weather", latitude=1.35, longitude=103.82)
        )
        query = "FastAPI hello world example"
        libraries = await call(
            "context7", "resolve-library-id", libraryName="FastAPI", query=query
        )
        match = re.search(r"library ID:\s*(/[\w.-]+/[\w.-]+)", libraries, re.IGNORECASE)
        if not match or "fastapi" not in match[1].lower():
            raise ValueError("No FastAPI ID")
        docs = await call("context7", "query-docs", libraryId=match[1], query=query)
        if "fastapi" not in docs.lower():
            raise ValueError("No FastAPI documentation")
        return {
            "agent_id": aid,
            "trace_id": trace,
            "utc": utc,
            "singapore": weather["current"],
            "units": weather["current_units"],
            "source": weather["source"],
            "library": match[1],
            "documentation": docs[:220],
        }


@app.get("/")
def health():
    return {"agent_id": aid}


@app.post("/")
async def send(request: Request):
    data = await request.json()
    reply = {"jsonrpc": "2.0", "id": data.get("id")}
    msg = data.get("params", {}).get("message", {})
    if data.get("method") != "message/send" or [
        p.get("text") for p in msg.get("parts", [])
    ] != ["check"]:
        return dict(**reply, error={"code": -32602, "message": "Send check"})
    trace = (
        request.headers.get("x-litellm-trace-id")
        or msg.get("messageId")
        or str(uuid4())
    )
    try:
        result = await check(trace)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(trace, type(exc).__name__, flush=True)
        return dict(
            **reply,
            error={
                "code": -32000,
                "message": "MCP check failed: " + type(exc).__name__,
            },
        )
    return dict(
        **reply,
        result={
            "kind": "message",
            "role": "agent",
            "messageId": str(uuid4()),
            "parts": [{"kind": "text", "text": json.dumps(result, ensure_ascii=False)}],
        },
    )


@app.get("/.well-known/agent-card.json")
def discovery():
    return card
