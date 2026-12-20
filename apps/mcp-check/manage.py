"""Host-side provisioning and end-to-end check for the isolated Compose project."""

import json
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from spec import card, name, tools

deploy = Path(__file__).resolve().parents[2] / "deploy/compose"
env = dict(
    line.split("=", 1)
    for line in (deploy / ".env.mcp-check").read_text().splitlines()
    if "=" in line
)
base = "http://127.0.0.1:" + env["LITELLM_PORT"]
private = deploy / ".env.mcp-agent"


def api(path, data=None, key=None, trace=None):
    headers = {
        "Authorization": "Bearer " + (key or env["LITELLM_MASTER_KEY"]),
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


def setup():
    if private.exists():
        raise SystemExit("Agent credentials already provisioned")
    servers = {s["server_name"]: s["server_id"] for s in api("/v1/mcp/server")}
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
    if agent["agent_card_params"]["url"] != card["url"]:
        raise SystemExit("Unexpected agent endpoint")
    aid = agent["agent_id"]
    print("Agent", aid)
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
    with private.open("x") as f:
        private.chmod(0o600)
        f.write(f"AGENT_ID={aid}\nAGENT_KEY={k['key']}\n")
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
    if sys.argv[1:] == ["setup"]:
        setup()
    elif sys.argv[1:] == ["check"]:
        verify()
    else:
        raise SystemExit("manage.py setup | check")
