"""Exercise the actual LiteLLM proxy against a loopback-only synthetic model."""

import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx
import yaml

phone = "13800000000"
identity = "99000020000101001X"
email = "probe@example.invalid"
pem = "-----BEGIN PRIVATE KEY-----\nZmFrZQ==\n-----END PRIVATE KEY-----"
secret = "sk-" + "test" * 8
samples = [phone, identity, email, "4111 1111 1111 1111"]
seen = []


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = data["messages"][-1]["content"]
        seen.append((self.path, prompt))
        if self.path.startswith("/failover/"):
            self.send_error(503, "Simulated outage")
            return
        stream = data.get("stream", False)
        self.send_response(200)
        self.send_header(
            "Content-Type", "text/event-stream" if stream else "application/json"
        )
        self.end_headers()
        output = (
            "返回 "
            + " ".join(samples + [secret, 'password="example with spaces"', pem])
            + " 结束"
            if prompt == "output"
            else "ok"
        )

        if prompt.startswith("请核对工单"):
            output = f"工单 TS-2048 已登记。请通过原渠道核实手机号 {phone} 和邮箱 {email}，无需再次提交证件或卡号。"

        completion_id = "chatcmpl-" + uuid4().hex

        def response(content, finish):
            message = {"role": "assistant", "content": content}
            return json.dumps(
                {
                    "id": completion_id,
                    "created": int(time.time()),
                    "model": "gpt-4o-mini",
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 2,
                        "total_tokens": 5,
                    },
                    "object": "chat.completion.chunk" if stream else "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "delta" if stream else "message": message,
                            "finish_reason": finish,
                        }
                    ],
                }
            )

        if stream:
            for chunk in [output[i : i + 5] for i in range(0, len(output), 5)] + [""]:
                self.wfile.write(
                    (
                        "data: " + response(chunk, None if chunk else "stop") + "\n\n"
                    ).encode()
                )
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            self.wfile.write(response(output, "stop").encode())


def run_case(client, agent, route, key):
    raw = " ".join(samples)
    masked = "[CN_MOBILE_REDACTED] [CN_ID_REDACTED] [EMAIL_REDACTED] [CARD_REDACTED]"

    def ask(text, stream=False, trace=None, **extra):
        return client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer " + key,
                "x-litellm-trace-id": trace or str(uuid4()),
            },
            json={
                "model": route,
                "messages": [{"role": "user", "content": text}],
                "stream": stream,
                **extra,
            },
        )

    def content(response):
        if response.status_code != 200:
            print("Unexpected proxy status", response.status_code)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]

    expected = raw if agent == "support" and route == "internal" else masked
    assert content(ask("普通文本 12345")) == "ok"
    assert seen[-1][1] == "普通文本 12345"
    if route == "internal":
        before = len(seen)
        override = ask(raw, api_base="http://127.0.0.1:1")
        assert override.status_code in (400, 401, 403) and len(seen) == before
    for credential in [
        secret,
        "密码：fake123",
        "password=test-only",
        "api_key=example-only",
        "Authorization: Bearer fake-token-123",
        'password="example with spaces"',
        "-----BEGIN PRIVATE KEY-----",
    ]:
        before = len(seen)
        r = ask(credential)
        assert (
            r.status_code in (400, 403)
            and len(seen) == before
            and credential not in r.text
        ), (r.status_code, credential[:2])
    before = len(seen)
    assert ask(secret, guardrails=[]).status_code in (400, 401, 403)
    assert len(seen) == before
    assert content(ask("+86 138-0000-0000")) == "ok"
    assert seen[-1][1] == (
        "+86 138-0000-0000" if expected == raw else "[CN_MOBILE_REDACTED]"
    )
    assert content(ask(raw, trace=f"kya-{agent}-{route}")) == "ok"
    if route == "failover":
        assert seen[-2:] == [
            ("/failover/v1/chat/completions", masked),
            ("/external/v1/chat/completions", masked),
        ]
    else:
        assert seen[-1] == (f"/{route}/v1/chat/completions", expected)
    if agent != "support":
        assert (
            content(
                ask(
                    raw,
                    trace=f"spoof-{agent}-{route}",
                    metadata={"agent_id": "support", "trusted": True},
                )
            )
            == "ok"
        )
        assert seen[-1][1] == masked
    if agent == "support" and route == "external":
        request = f"请核对工单 TS-2048 的退款资料。手机号 {phone}，邮箱 {email}，证件号 {identity}，卡号 {samples[3]}。"
        reply = content(ask(request))
        received = seen[-1][1]
        assert (
            received
            == "请核对工单 TS-2048 的退款资料。手机号 [CN_MOBILE_REDACTED]，邮箱 [EMAIL_REDACTED]，证件号 [CN_ID_REDACTED]，卡号 [CARD_REDACTED]。"
        )
        assert (
            reply
            == "工单 TS-2048 已登记。请通过原渠道核实手机号 [CN_MOBILE_REDACTED] 和邮箱 [EMAIL_REDACTED]，无需再次提交证件或卡号。"
        )
        print(
            "PASS TS-2048 customer dialogue, four input fields and two output fields masked"
        )
        if os.getenv("L3_TEST_EVIDENCE") == "1":
            print(
                "DIALOGUE",
                json.dumps(
                    {"request": request, "received": received, "reply": reply},
                    ensure_ascii=False,
                ),
            )
    target = (
        "返回 "
        + expected
        + " [API_KEY_REDACTED] [PASSWORD_REDACTED] [CREDENTIAL_REDACTED] 结束"
    )
    out = content(ask("output"))
    assert out == target, out
    r = ask("output", True)
    r.raise_for_status()
    parts = []
    for line in r.iter_lines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:])["choices"]:
                parts.append(choice["delta"].get("content") or "")
    assert "".join(parts) == target, "".join(parts)
    assert "data: [DONE]" in r.text
    print(
        "PASS",
        agent,
        route,
        "plaintext" if expected == raw else "masked",
        "credentials blocked, normal + stream OK",
    )


def main():
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Model) as backend,
        tempfile.TemporaryDirectory() as tmp,
    ):
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        cfg = yaml.safe_load(json.load(sys.stdin)["configs"]["routes"]["content"])
        assert cfg["litellm_settings"]["cache"] is False
        cfg["litellm_settings"].pop("cache_params")
        base = f"http://127.0.0.1:{backend.server_port}"
        os.environ["CUSTOMER_PLAINTEXT_AGENTS"] = "support"
        os.environ["CUSTOMER_INTERNAL_BASES"] = (
            base + "/internal/v1," + base + "/failover/v1"
        )
        cfg["model_list"] = [
            {
                "model_name": route,
                "litellm_params": {
                    "model": "openai/gpt-4o-mini",
                    "api_key": "local",
                    "api_base": base + "/" + route + "/v1",
                },
            }
            for route in ("internal", "external", "failover")
        ]
        cfg["router_settings"] = {
            "fallbacks": [{"failover": ["external"]}],
            "num_retries": 0,
        }
        cfg["general_settings"].pop("coordination_redis")
        cfg["general_settings"]["proxy_batch_write_at"] = 1
        master = "sk-" + secrets.token_hex(24)
        cfg["general_settings"]["master_key"] = master
        real = "--kya" in sys.argv
        keys = {name: "sk-" + name for name in ("support", "other", "unbound")}
        if not real:
            cfg["general_settings"]["custom_auth"] = "probe_auth.authenticate"
            cfg["general_settings"].pop("database_url")
        else:
            os.environ["CUSTOMER_PLAINTEXT_AGENTS"] = ""
        path = Path(tmp) / "proxy.yaml"
        path.write_text(yaml.safe_dump(cfg))
        with httpx.Client(
            base_url="http://127.0.0.1:4000",
            headers={"Authorization": "Bearer " + master},
            timeout=25,
        ) as client:
            if real:
                with proxy(client, path):
                    ids, keys = provision(client)
                os.environ["CUSTOMER_PLAINTEXT_AGENTS"] = ids["support"]
                os.environ["DISABLE_SCHEMA_UPDATE"] = "true"
            with proxy(client, path):
                for agent in ("support", "other"):
                    for route in ("internal", "external"):
                        run_case(client, agent, route, keys[agent])
                run_case(client, "unbound", "internal", keys["unbound"])
                run_case(client, "support", "failover", keys["support"])
                if real:
                    from check_tasks import check

                    os.environ["L3_ADMIN"] = secrets.token_urlsafe(32)
                    os.environ["L3_DB"] = str(Path(tmp) / "tasks.sqlite")
                    install_registry()
                    check(
                        ids["support"],
                        ids["other"],
                        lambda: lifecycle(client, keys["support"]),
                        lambda: replace_key(client, ids["support"]),
                        proxy=client,
                    )
                    # Allow the asynchronous spend writer (1s plus up to 5s jitter) to flush.
                    time.sleep(8)
        backend.shutdown()


@contextmanager
def proxy(client, path):
    log = path.with_suffix(".log")
    with log.open("w") as f:
        proc = subprocess.Popen(
            ["litellm", "--config", str(path), "--host", "127.0.0.1", "--port", "4000"],
            stdout=f,
            stderr=f,
        )
        try:
            for _ in range(180):
                if proc.poll() is not None:
                    break
                try:
                    ready = client.get("/health/liveliness").is_success
                except httpx.ConnectError:
                    ready = False
                if ready:
                    yield
                    return
                time.sleep(0.5)
            raise RuntimeError(
                "Proxy failed to start. Check database readiness and image versions."
            )
        finally:
            proc.terminate()
            proc.wait(timeout=15)


def provision(client):
    ids, keys = {}, {}
    for name in ("support", "other", "unbound"):
        payload = {
            "key_alias": "kya-" + name,
            "duration": "10m",
            "allowed_routes": ["/v1/chat/completions"],
            "models": ["internal", "external", "failover"],
            "metadata": {"owner": "SovereignAI", "purpose": "KYA validation"},
        }
        if name != "unbound":
            agent = (
                client.post(
                    "/v1/agents",
                    json={
                        "agent_name": "kya-" + name,
                        "litellm_params": {
                            "make_public": False,
                            "require_trace_id_on_calls_by_agent": True,
                        },
                    },
                )
                .raise_for_status()
                .json()
            )
            ids[name] = payload["agent_id"] = agent["agent_id"]
        result = client.post("/key/generate", json=payload).raise_for_status().json()
        assert result.get("agent_id") == ids.get(name) and result.get("expires")
        keys[name] = result["key"]
    assert ids["support"] != ids["other"]
    print("PASS registered two agents and issued scoped expiring keys")
    return ids, keys


def install_registry():
    # Only the disposable KYA database gets DDL during acceptance.
    import psycopg
    from psycopg import sql

    password = secrets.token_hex(24)
    with psycopg.connect(os.environ["DATABASE_URL"]) as db:
        db.execute(
            sql.SQL("CREATE ROLE l3_reader LOGIN PASSWORD {}").format(
                sql.Literal(password)
            )
        )
        db.execute(Path("/tasks/active_keys.sql").read_text())
    dsn = f"postgresql://l3_reader:{password}@127.0.0.1:5432/litellm"
    with psycopg.connect(dsn) as db:
        assert (
            db.execute("SELECT count(*) FROM sovereign_l3.active_keys").fetchone()[0]
            == 2
        )
        assert not db.execute(
            """SELECT has_table_privilege(current_user, 'public."LiteLLM_VerificationToken"', 'SELECT')"""
        ).fetchone()[0]
    os.environ["L3_REGISTRY_DSN"] = dsn
    print(
        "PASS registry reader can see active bindings without access to the token table"
    )


def replace_key(client, agent):
    response = client.post(
        "/key/generate",
        json={
            "agent_id": agent,
            "key_alias": "kya-support",
            "duration": "10m",
            "allowed_routes": ["/v1/chat/completions"],
            "models": ["internal"],
        },
    )
    response.raise_for_status()
    assert response.json()["agent_id"] == agent


def lifecycle(client, key):
    headers = {"Authorization": "Bearer " + key}
    data = {"model": "internal", "messages": [{"role": "user", "content": "test"}]}
    before = len(seen)
    r = client.post("/v1/chat/completions", json=data, headers=headers)
    assert r.status_code == 400 and "x-litellm-trace-id" in r.text, r.status_code
    headers["x-litellm-trace-id"] = str(uuid4())
    denied = client.get("/mcp-rest/tools/list", headers=headers)
    assert denied.status_code in (401, 403), denied.status_code
    print("PASS chat key denied MCP access")
    client.post("/key/delete", json={"keys": [key]}).raise_for_status()
    r = client.post("/v1/chat/completions", json=data, headers=headers)
    assert r.status_code in (401, 403) and len(seen) == before, r.status_code
    print("PASS missing trace and revoked key rejected")


if __name__ == "__main__":
    main()
