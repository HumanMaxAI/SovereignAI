"""Exercise the management API and actual Streamable HTTP MCP transport."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import uvicorn


def check(agent_id="support"):
    server = uvicorn.Server(
        uvicorn.Config(
            "server:app",
            host="127.0.0.1",
            port=8000,
            access_log=False,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if not thread.is_alive():
                raise RuntimeError("Startup failed")
            if server.started:
                break
            time.sleep(0.1)
        with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as client:
            scenario(client, os.environ["L3_ADMIN"], agent_id)
    finally:
        server.should_exit = True
        thread.join(5)


def scenario(client, admin, agent_id="support"):
    def api(token, op, expected=200, **args):
        r = client.post(
            "/v1/" + op, headers={"Authorization": "Bearer " + token}, json=args
        )
        assert r.status_code == expected, (op, r.status_code)
        return r.json()

    def issue(uid, role, tenant="a"):
        return api(admin, "issue", tenant=tenant, id=uid, role=role)["token"]

    def rpc(token, method, params, expected=200):
        r = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        assert r.status_code == expected, (method, r.status_code, r.text[:100])
        if expected == 200:
            return r.json()["result"]

    def tool(name, token=None, **args):
        result = rpc(token or agent, "tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            return {"outcome": "invalid"}
        return result["structuredContent"]

    def delegate(ceiling=500, **kw):
        return api(
            user, "delegate", ticket="case1", agent=agent_id, ceiling=ceiling, **kw
        )["task"]

    def proposal(task, amount=300):
        result = tool("propose_refund", task=task, amount=amount)
        assert result["outcome"] == "approval_required", result
        return result["action"]

    def review(action, approve=True):
        api(reviewer, "review", action=action, approve=approve)

    user = issue("alice", "user")
    other = issue("bob", "user")
    reviewer = issue("manager", "reviewer")
    agent = issue(agent_id, "agent")
    alternate = issue("worker", "agent")
    issue("foreign", "agent", "b")
    api(admin, "publish", tenant="a", ceiling=500, enabled=True)
    api(admin, "ticket", tenant="a", ticket="case1", owner="alice", balance=2000)
    api(other, "delegate", 403, ticket="case1", agent=agent_id)
    api(user, "delegate", 403, ticket="case1", agent="foreign")
    api(user, "delegate", 403, ticket="case1", agent=agent_id, ceiling=501)
    api(agent, "publish", 403, tenant="a", ceiling=900, enabled=True)
    rpc(user, "tools/list", {}, 403)
    assert len(rpc(agent, "tools/list", {})["tools"]) == 3
    task = delegate()
    old = agent
    agent = api(admin, "rotate", tenant="a", id=agent_id)["token"]
    rpc(old, "tools/list", {}, 403)
    assert tool("read_ticket", task=task)["balance"] == 2000
    assert tool("read_ticket", alternate, task=task)["outcome"] == "denied"
    assert tool("propose_refund", task=task, amount=501)["outcome"] == "denied"
    assert tool("propose_refund", task=delegate(0), amount=1)["outcome"] == "denied"
    print("PASS tenant, owner, Agent, tool and amount checks")
    act = proposal(task)
    assert tool("execute_refund", action=act)["outcome"] == "denied"
    api(user, "review", 403, action=act, approve=True)
    assert api(reviewer, "queue")["pending"][0]["amount"] == 300
    review(act, False)
    assert tool("execute_refund", action=act)["outcome"] == "denied"
    act = proposal(task)
    review(act)
    rpc(
        agent,
        "tools/call",
        {"name": "execute_refund", "arguments": {"action": act, "amount": 301}},
        400,
    )
    assert tool("execute_refund", alternate, action=act)["outcome"] == "denied"
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(lambda _: tool("execute_refund", action=act)["outcome"], range(2))
        )
    assert sorted(results) == ["denied", "executed"], results
    assert tool("read_ticket", task=task)["balance"] == 1700
    assert tool("propose_refund", task=task, amount=201)["outcome"] == "denied"
    print(
        "PASS approval, rejection, argument binding, concurrent replay, cumulative cap"
    )
    task = delegate()
    act = proposal(task)
    review(act)
    api(other, "revoke", 403, task=task)
    api(user, "revoke", task=task)
    assert tool("execute_refund", action=act)["reason"] == "inactive_task"
    task = delegate()
    act = proposal(task)
    review(act)
    api(admin, "publish", tenant="a", ceiling=200, enabled=True)
    assert tool("execute_refund", action=act)["reason"] == "inactive_policy"
    assert [p["revision"] for p in api(admin, "policies", tenant="a")["policies"]] == [
        2,
        1,
    ]
    short = delegate(0, ttl=1)
    time.sleep(1.1)
    assert tool("read_ticket", task=short)["reason"] == "inactive_task"
    task = delegate(200)
    act = proposal(task, 100)
    review(act)
    api(admin, "disable", tenant="a", id="manager")
    assert tool("execute_refund", action=act)["reason"] == "reviewer_inactive"
    api(admin, "disable", tenant="a", id=agent_id)
    rpc(agent, "tools/list", {}, 403)
    events = api(admin, "audit", tenant="a")["events"]
    assert len([e for e in events if e["outcome"] == "executed"]) == 1
    executed = next(e for e in events if e["outcome"] == "executed")
    assert (
        executed["agent"],
        executed["owner"],
        executed["amount"],
        executed["ticket"],
    ) == (agent_id, "alice", 300, "case1")
    assert agent not in str(events) and user not in str(events)
    assert all(e["tenant"] == "a" for e in events)
    print("PASS revocation, expiry, policy changes, identity disablement and audit")


if __name__ == "__main__":
    check()
