"""Offline tool fixtures. Only KYA mode uses the real LiteLLM MCP gateway."""

import os
import secrets
import threading
import time
from contextlib import contextmanager

import uvicorn
from fastapi import FastAPI, Request
from mcp.server.mcpserver import MCPServer


@contextmanager
def downstream(proxy=None):
    calls = []
    base = "http://127.0.0.1:8123"
    if proxy is not None:
        m = MCPServer("fixtures", log_level="ERROR")

        @m.tool()
        def utc_time() -> str:
            """Return fixture time."""
            calls.append(("utc_time", {}))
            return "12:00 UTC"

        @m.tool()
        def current_weather(latitude: float, longitude: float) -> str:
            """Return fixture weather."""
            calls.append(
                ("current_weather", {"latitude": latitude, "longitude": longitude})
            )
            return "sunny"

        @m.tool(name="query-docs")
        def docs(libraryId: str, query: str) -> str:
            """Return fixture documentation."""
            calls.append(("query-docs", {"libraryId": libraryId, "query": query}))
            return "fixture docs"

        app = m.streamable_http_app(stateless_http=True, json_response=True)
    else:
        app = FastAPI()

        @app.post("/mcp-rest/tools/call")
        async def call(request: Request):
            data = await request.json()
            if request.headers["authorization"] != "Bearer " + key:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": "private-upstream-detail"}],
                }
            assert request.headers["x-litellm-trace-id"]
            assert data["server_id"] == "fixtures"
            calls.append((data["name"], data["arguments"]))
            return {"content": [{"type": "text", "text": "fixture"}], "isError": False}

    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=8123, log_level="warning", access_log=False
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        if proxy is None:
            sid = "fixtures"
            key = secrets.token_urlsafe(32)
        else:
            proxy.post(
                "/v1/mcp/server",
                json={
                    "server_name": "fixtures",
                    "url": base + "/mcp",
                    "transport": "http",
                },
            ).raise_for_status()
            sid = next(
                s["server_id"]
                for s in proxy.get("/v1/mcp/server").raise_for_status().json()
                if s["server_name"] == "fixtures"
            )
            key = (
                proxy.post(
                    "/key/generate",
                    json={
                        "duration": "10m",
                        "allowed_routes": ["/mcp-rest/tools/call"],
                        "object_permission": {
                            "mcp_servers": [sid],
                            "mcp_tool_permissions": {
                                sid: ["utc_time", "current_weather", "query-docs"]
                            },
                        },
                    },
                )
                .raise_for_status()
                .json()["key"]
            )
            base = "http://127.0.0.1:4000"
        os.environ.update(L3_MCP_BASE=base, L3_MCP_KEY=key)
        yield sid, calls
    finally:
        server.should_exit = True
        thread.join(5)
        os.environ.pop("L3_MCP_BASE", None)
        os.environ.pop("L3_MCP_KEY", None)


def rules(server_id, agent):
    return [
        {
            "name": name,
            "owner": "alice",
            "agent": agent,
            "server_id": server_id,
            "tool": tool,
            "arguments": args,
        }
        for name, tool, args in [
            ("clock", "utc_time", {}),
            ("weather", "current_weather", {"latitude": 1.35, "longitude": 103.82}),
            (
                "docs",
                "query-docs",
                {
                    "libraryId": "/websites/fastapi_tiangolo",
                    "query": "FastAPI hello world example",
                },
            ),
        ]
    ]


def verify(resources, calls, tool, delegate, alternate):
    task = delegate(0, resources=["clock", "weather", "docs"])
    for r in resources:
        result = tool(
            "invoke_resource", task=task, resource=r["name"], arguments=r["arguments"]
        )
        assert result["outcome"] == "succeeded", result
    assert calls == [(r["tool"], r["arguments"]) for r in resources]
    for task_id, name, args, token in [
        (task, "clock", {"url": "https://override.invalid"}, None),
        (task, "weather", {"latitude": 1.35, "longitude": 0}, None),
        (
            task,
            "docs",
            {"libraryId": "/other", "query": "FastAPI hello world example"},
            None,
        ),
        (
            task,
            "docs",
            {
                "libraryId": "/websites/fastapi_tiangolo",
                "query": "synthetic-private-query",
            },
            None,
        ),
        (task, "clock", {}, alternate),
        (task, "unknown", {}, None),
        (delegate(0), "clock", {}, None),
    ]:
        result = tool(
            "invoke_resource", token, task=task_id, resource=name, arguments=args
        )
        assert result["outcome"] == "denied", result
    assert len(calls) == 3
    print(
        "PASS clock, weather and documentation fixtures. Seven denials produced zero extra calls"
    )
    original = os.environ["L3_MCP_KEY"]
    try:
        os.environ["L3_MCP_KEY"] = "sk-" + secrets.token_hex(24)
        failure = tool("invoke_resource", task=task, resource="clock", arguments={})
        assert failure["outcome"] == "failed" and "content" not in failure
        assert len(calls) == 3
    finally:
        os.environ["L3_MCP_KEY"] = original
    print("PASS upstream failure is reported without forwarding its body")
    return task
