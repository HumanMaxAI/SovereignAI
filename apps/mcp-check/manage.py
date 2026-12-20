"""Host-side provisioning and end-to-end check for the active OPC project."""

import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from spec import card, name, tools

deploy = Path(__file__).resolve().parents[2] / "deploy/compose"


def settings(path):
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )


def configure():
    global base, private, master
    env = settings(Path(os.getenv("LLMOPS_ENV_FILE", deploy / ".env")))
    port = os.getenv("MCP_PORT") or env["LITELLM_PORT"]
    base = f"http://127.0.0.1:{int(port)}"
    master = os.getenv("LITELLM_MASTER_KEY") or env["LITELLM_MASTER_KEY"]
    project = os.getenv("LLMOPS_PROJECT_NAME") or "sovereignai-opc"
    private = Path(os.getenv("LLMOPS_AGENT_FILE", deploy / f".env.mcp-agent.{project}"))


endpoints = {
    "clock": "http://clock:8000/mcp",
    "weather": "http://weather:8000/mcp",
    "context7": "https://mcp.context7.com/mcp",
}


def api(path, data=None, key=None, trace=None):
    headers = {
        "Authorization": "Bearer " + (key or master),
        "Content-Type": "application/json",
    }
    if trace:
        headers["x-litellm-trace-id"] = trace
    req = Request(
        base + path,
        headers=headers,
        data=None if data is None else json.dumps(data).encode(),
    )
    with urlopen(req, timeout=100) as response:
        return json.load(response)


def ensure_servers():
    registered = {s["server_name"]: s for s in api("/v1/mcp/server")}
    for label, url in endpoints.items():
        if label not in registered:
            api(
                "/v1/mcp/server",
                {"server_name": label, "url": url, "transport": "http"},
            )
    current = {s["server_name"]: s for s in api("/v1/mcp/server")}
    for label, url in endpoints.items():
        server = current.get(label, {})
        if (server.get("url") or "").rstrip("/") != url or server.get(
            "transport"
        ) != "http":
            raise SystemExit(f"Missing or conflicting MCP endpoint: {label}")
    return {label: current[label]["server_id"] for label in endpoints}


def setup():
    servers = ensure_servers()
    permissions = {servers[s]: v for s, v in tools.items()}
    scope = {
        "mcp_servers": list(permissions),
        "mcp_tool_permissions": permissions,
        "agents": [],
    }
    agent = next((a for a in api("/v1/agents") if a["agent_name"] == name), None)
    if not agent:
        agent = api(
            "/v1/agents",
            {
                "agent_name": name,
                "agent_card_params": card,
                "object_permission": scope,
                "litellm_params": {
                    "make_public": False,
                    "require_trace_id_on_calls_by_agent": True,
                },
            },
        )
    if (
        not agent.get("enabled", True)
        or agent["agent_card_params"]["url"] != card["url"]
    ):
        raise SystemExit("Unexpected agent endpoint")
    aid = agent["agent_id"]
    print("Agent", aid)
    if private.exists():
        creds = settings(private)
        if creds.get("AGENT_ID") == aid and creds.get("AGENT_KEY"):
            try:
                # A valid agent key must be rejected when the trace header is absent.
                api("/mcp-rest/tools/list", key=creds["AGENT_KEY"])
            except HTTPError as error:
                with error:
                    detail = error.read().decode(errors="replace")
                if error.code == 400 and "x-litellm-trace-id" in detail:
                    print("Reusing trace-bound agent key")
                    return
                if error.code != 401:
                    raise
            else:
                raise SystemExit("Agent key accepted without required trace ID")

    k = api(
        "/key/generate",
        {
            "agent_id": aid,
            "key_alias": name + "-" + uuid4().hex[:8],
            "duration": "24h",
            "allowed_routes": ["/mcp-rest/tools/list", "/mcp-rest/tools/call"],
            "object_permission": scope,
            "metadata": {
                "purpose": "MCP integration check",
                "owner": "SovereignAI OPC",
            },
        },
    )
    if k.get("agent_id") != aid:
        raise SystemExit("Missing key binding")
    with tempfile.NamedTemporaryFile("w", dir=private.parent, delete=False) as f:
        f.write(f"AGENT_ID={aid}\nAGENT_KEY={k['key']}\n")
    os.replace(f.name, private)
    print("Bound", k["key_alias"], k.get("expires"))


def verify():
    creds = dict(line.split("=", 1) for line in private.read_text().splitlines())
    aid = creds["AGENT_ID"]
    key = creds["AGENT_KEY"]
    agent = api("/v1/agents/" + aid)
    if (
        agent["agent_name"] != name
        or not agent["enabled"]
        or agent["agent_card_params"]["url"] != card["url"]
    ):
        raise SystemExit("Unexpected or disabled registration")

    def denied(code, reason, *args, **kwargs):
        try:
            api(*args, key=key, **kwargs)
        except HTTPError as e:
            if e.code == code and reason in e.read().decode():
                print("Denied", code, reason)
                return
            raise
        raise SystemExit("Expected rejection")

    denied(400, "x-litellm-trace-id", "/mcp-rest/tools/list")
    ids = {s["server_name"]: s["server_id"] for s in api("/v1/mcp/server")}
    for server, tool, args in [
        ("clock", "unix_time", {}),
        ("weather", "daily_forecast", {"latitude": 1.35, "longitude": 103.82}),
    ]:
        denied(
            403,
            tool,
            "/mcp-rest/tools/call",
            {"server_id": ids[server], "name": tool, "arguments": args},
            trace=str(uuid4()),
        )
    trace = str(uuid4())
    msg = {
        "kind": "message",
        "messageId": trace,
        "role": "user",
        "parts": [{"kind": "text", "text": "check"}],
    }
    response = api(
        "/a2a/" + aid,
        {
            "jsonrpc": "2.0",
            "id": trace,
            "method": "message/send",
            "params": {"message": msg},
        },
        trace=trace,
    )
    result = json.loads(response["result"]["parts"][0]["text"])
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["agent_id"] != aid or result["trace_id"] != trace:
        raise SystemExit("Agent or trace mismatch")


if __name__ == "__main__":
    configure()
    if sys.argv[1:] == ["servers"]:
        ensure_servers()
    elif sys.argv[1:] == ["setup"]:
        setup()
    elif sys.argv[1:] == ["check"]:
        verify()
    else:
        raise SystemExit("manage.py setup | check")
