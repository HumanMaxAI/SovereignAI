"""Exercise the management API and actual Streamable HTTP MCP transport."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import check_resources
import httpx
import uvicorn
from langfuse_config import load_config


def check(
    agent_id="support",
    alternate_id="worker",
    revoke_key=None,
    replace_key=None,
    proxy=None,
):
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
        with (
            check_resources.downstream(proxy) as fixture,
            httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as client,
        ):
            scenario(
                client,
                os.environ["L3_ADMIN"],
                agent_id,
                alternate_id,
                revoke_key,
                replace_key,
                fixture,
            )
    finally:
        server.should_exit = True
        thread.join(5)


def scenario(client, admin, agent_id, alternate_id, revoke_key, replace_key, fixture):
    def api(token, op, expected=200, **args):
        r = client.post(
            "/v1/" + op, headers={"Authorization": "Bearer " + token}, json=args
        )
        assert r.status_code == expected, (op, r.status_code)
        return r.json()

    def issue(uid, role, tenant="a"):
        params = {}
        if revoke_key and role == "agent":
            params["key_alias"] = "kya-support" if uid == agent_id else "kya-other"
        return api(admin, "issue", tenant=tenant, id=uid, role=role, **params)["token"]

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
    alternate = issue(alternate_id, "agent")
    if revoke_key:
        api(
            admin,
            "issue",
            403,
            tenant="a",
            id="foreign",
            role="agent",
            key_alias="kya-other",
        )
        api(admin, "issue", 403, tenant="a", id="foreign", role="agent")
    else:
        issue("foreign", "agent", "b")
    sid, calls = fixture
    rules = check_resources.rules(sid, agent_id)
    api(admin, "publish", tenant="a", ceiling=500, enabled=True, resources=rules)
    api(admin, "ticket", tenant="a", ticket="case1", owner="alice", balance=2000)
    api(other, "delegate", 403, ticket="case1", agent=agent_id)
    api(user, "delegate", 403, ticket="case1", agent="foreign")
    api(user, "delegate", 403, ticket="case1", agent=agent_id, ceiling=501)
    api(agent, "publish", 403, tenant="a", ceiling=900, enabled=True)
    rpc(user, "tools/list", {}, 403)
    assert len(rpc(agent, "tools/list", {})["tools"]) == 4
    # Client errors for deeply nested and oversized bodies must not reach MCP tools.
    mcp_headers = {
        "Authorization": "Bearer " + agent,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    deep = b"[" * 50000 + b"]" * 50000
    assert (
        client.post("/mcp", headers=mcp_headers, content=deep).status_code == 400
    )
    large = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{},"pad":"'
        + b"x" * (1024 * 1024)
        + b'"}'
    )
    assert (
        client.post("/mcp", headers=mcp_headers, content=large).status_code == 413
    )
    resource_task = check_resources.verify(rules, calls, tool, delegate, alternate)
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
    revoked_task = task
    revoked_action = act
    foreign_user = api(
        admin, "issue", tenant="b", id="foreign-user", role="user"
    )["token"]
    api(other, "revoke", 403, task=task)
    api(agent, "revoke", 403, task=task)
    api(foreign_user, "revoke", 403, task=task)
    api(user, "revoke", task=revoked_task)
    # Repeating the owner revoke stays allowed.
    api(user, "revoke", task=revoked_task)
    assert tool("execute_refund", action=act)["reason"] == "inactive_task"
    task = delegate()
    act = proposal(task)
    review(act)
    revoked = delegate(0, resources=["clock"])
    api(user, "revoke", task=revoked)
    assert (
        tool("invoke_resource", task=revoked, resource="clock", arguments={})["reason"]
        == "inactive_task"
    )
    child_rule = dict(rules[0], name="child-clock", agent=alternate_id)
    candidate = {
        "tenant": "a",
        "ceiling": 200,
        "enabled": True,
        "resources": [*rules, child_rule],
        "delegates": [alternate_id],
        "expected_revision": 1,
    }
    samples = [
        {"owner": "alice", "agent": agent_id, **args}
        for args in (
            {"ceiling": 300},
            {"delegates": [alternate_id]},
            {"resources": ["clock"]},
        )
    ]
    api(user, "preview", 403, **candidate)
    preview = api(admin, "preview", samples=samples, **candidate)
    assert preview["base_revision"] == 1 and preview["next_revision"] == 2
    assert preview["invalidated"]["approved"] == 1
    assert preview["resources"]["added"] == ["child-clock"]
    assert [(r["before"], r["after"]) for r in preview["simulations"]] == [
        ("policy_allows", "policy_denied"),
        ("delegation_denied", "policy_allows"),
        ("policy_allows", "policy_allows"),
    ]
    assert tool("read_ticket", task=task)["balance"] == 1700
    assert len(calls) == 3
    if os.getenv("L3_TEST_EVIDENCE") == "1" and not revoke_key:
        print("PREVIEW", json.dumps(preview))
    assert api(admin, "publish", **candidate)["revision"] == 2
    assert api(admin, "publish", 409, **candidate)["detail"] == "revision_conflict"
    print(
        "PASS preview preserved active tasks and tool call count, stale publish rejected with HTTP 409"
    )
    assert tool("execute_refund", action=act)["reason"] == "inactive_policy"
    assert [p["revision"] for p in api(admin, "policies", tenant="a")["policies"]] == [
        2,
        1,
    ]
    assert (
        tool("invoke_resource", task=resource_task, resource="clock", arguments={})[
            "reason"
        ]
        == "inactive_policy"
    )
    assert len(calls) == 3
    api(agent, "subdelegate", 403, task=delegate(0), agent=alternate_id)
    root = delegate(200, delegates=[alternate_id], resources=["clock"])
    api(agent, "subdelegate", 403, task=root, agent=alternate_id, ceiling=201)
    child = api(
        agent,
        "subdelegate",
        task=root,
        agent=alternate_id,
        resources=["child-clock"],
        ceiling=100,
    )["task"]
    assert (
        tool(
            "invoke_resource",
            alternate,
            task=child,
            resource="child-clock",
            arguments={},
        )["outcome"]
        == "succeeded"
    )
    assert len(calls) == 4
    proposed = tool("propose_refund", alternate, task=child, amount=100)["action"]
    pending = next(
        item for item in api(reviewer, "queue")["pending"] if item["id"] == proposed
    )
    assert pending["parent_task"] == pending["root_task"] == root
    review(proposed)
    api(user, "revoke", task=root)
    assert (
        tool("execute_refund", alternate, action=proposed)["reason"] == "inactive_task"
    )
    assert (
        tool(
            "invoke_resource",
            alternate,
            task=child,
            resource="child-clock",
            arguments={},
        )["reason"]
        == "inactive_task"
    )
    assert len(calls) == 4
    print("PASS delegated MCP permission and cascading revocation after approval")
    short = delegate(0, ttl=1)
    time.sleep(1.1)
    assert tool("read_ticket", task=short)["reason"] == "inactive_task"
    task = delegate(200)
    act = proposal(task, 100)
    review(act)
    api(admin, "disable", tenant="a", id="manager")
    assert tool("execute_refund", action=act)["reason"] == "reviewer_inactive"
    if revoke_key:
        reviewer = issue("manager2", "reviewer")
        act = proposal(task, 100)
        review(act)
        linked = delegate(100, resources=["clock"], delegates=[alternate_id])
        nested = api(
            agent, "subdelegate", task=linked, agent=alternate_id, ceiling=100
        )["task"]
        nested_action = tool("propose_refund", alternate, task=nested, amount=100)[
            "action"
        ]
        review(nested_action)
        revoke_key()
        assert (
            tool("execute_refund", alternate, action=nested_action)["reason"]
            == "inactive_binding"
        )
        print("PASS parent LiteLLM key deletion stops approved child refund")
        assert (
            tool("invoke_resource", task=linked, resource="clock", arguments={})[
                "reason"
            ]
            == "inactive_binding"
        )
        assert len(calls) == 4
        assert tool("execute_refund", action=act)["reason"] == "inactive_binding"
        assert tool("read_ticket", task=task)["reason"] == "inactive_binding"
        api(user, "delegate", 403, ticket="case1", agent=agent_id)
        api(admin, "rotate", 403, tenant="a", id=agent_id)
        replace_key()
        assert tool("execute_refund", action=act)["reason"] == "binding_changed"
        old = agent
        agent = api(admin, "rebind", tenant="a", id=agent_id, key_alias="kya-support")[
            "token"
        ]
        rpc(old, "tools/list", {}, 403)
        assert tool("execute_refund", action=act)["reason"] == "inactive_task"
        assert tool("read_ticket", task=delegate(0))["balance"] == 1700
        print("PASS alias reuse cannot restore approval, rebind requires a new grant")
        print(
            "PASS gateway key deletion stops approved execution, reads, delegation and rotation"
        )
    fresh = delegate(0)
    api(admin, "disable", tenant="a", id=agent_id)
    fresh_timeline = api(admin, "timeline", tenant="a", task=fresh)
    assert any(
        e["op"] == "disable"
        and e["task"] == fresh
        and e["outcome"] == "revoked"
        for e in fresh_timeline["events"]
    )
    rpc(agent, "tools/list", {}, 403)
    api(agent, "timeline", 403, tenant="a", task=child)
    api(admin, "timeline", 403, tenant="b", task=child)
    for _ in range(20):
        audit = api(admin, "timeline", tenant="a", task=child)
        assert audit["root_task"] == root
        assert all(e["task"] in (child, root) for e in audit["events"])
        assert {
            "delegate",
            "subdelegate",
            "invoke",
            "propose",
            "review",
            "execute",
            "revoke",
        } <= {e["op"] for e in audit["events"]}
        trace = next(e for e in audit["events"] if e["trace_id"])
        if not revoke_key or trace["gateway_status"] == "success":
            break
        time.sleep(0.5)
    assert trace["gateway_status"] == ("success" if revoke_key else "not_configured"), (
        trace["gateway_status"]
    )
    assert trace["elapsed_ms"] >= 0
    if load_config() is not None:
        assert trace["export_status"] == "accepted", trace["export_status"]
        verify_langfuse(trace["trace_id"])
    else:
        assert trace["export_status"] == "disabled"
    for event in audit["events"]:
        assert (
            not {"fingerprint", "arguments", "ticket", "amount", "content", "target"}
            & event.keys()
        )
    assert "case1" not in str(audit) and "fixture docs" not in str(audit)
    print(
        "PASS tenant-scoped root timeline, approvals and MCP evidence",
        trace["gateway_status"],
    )
    assert api(admin, "revoke", 403, task=child)["detail"] == "wrong_owner"
    admin_review = api(admin, "review", 403, action=act, approve=True)
    assert admin_review["detail"] == "wrong_role"
    admin_sub = api(
        admin, "subdelegate", 403, task=root, agent=alternate_id, ceiling=100
    )
    assert admin_sub["detail"] == "wrong_role"
    assert (
        api(admin, "delegate", 403, ticket="case1", agent=agent_id)["detail"]
        == "wrong_role"
    )
    assert api(admin, "queue", 403)["detail"] == "wrong_role"
    assert api(admin, "revoke", 403, task="f" * 32)["detail"] == "unknown_task"
    rpc(admin, "tools/list", {}, 403)
    api(alternate, "console", 403, tenant="a")
    events = api(admin, "audit", tenant="a")["events"]
    assert len([e for e in events if e["outcome"] == "executed"]) == 1
    executed = next(e for e in events if e["outcome"] == "executed")
    assert (
        executed["agent"],
        executed["owner"],
        executed["amount"],
        executed["ticket"],
    ) == (agent_id, "alice", 300, "case1")
    assert len([e for e in events if e["tool_status"] == "succeeded"]) == 4
    assert len([e for e in events if e["tool_status"] == "failed"]) == 1
    assert "private-upstream-detail" not in str(events)
    assert "synthetic-private-query" not in str(events)
    assert [
        (e["actor"], e["outcome"])
        for e in events
        if e["op"] == "revoke" and e["task"] == revoked_task
    ] == [
        ("bob", "wrong_owner"),
        (agent_id, "wrong_owner"),
        ("alice", "allowed"),
        ("alice", "allowed"),
    ]
    assert any(
        e["op"] == "execute"
        and e["action"] == revoked_action
        and e["task"] == revoked_task
        and e["outcome"] == "inactive_task"
        for e in events
    )
    for op, outcome in (
        ("revoke", "wrong_owner"),
        ("delegate", "wrong_role"),
        ("queue", "wrong_role"),
        ("authenticate", "wrong_role"),
    ):
        assert any(
            e["op"] == op and e["actor"] == "admin" and e["outcome"] == outcome
            for e in events
        ), (op, outcome)
    assert any(
        e["op"] == "review"
        and e["actor"] == "admin"
        and e["outcome"] == "wrong_role"
        and e["action"] == act
        and e["task"]
        for e in events
    )
    assert any(
        e["op"] == "subdelegate"
        and e["actor"] == "admin"
        and e["outcome"] == "wrong_role"
        and e["task"] == root
        for e in events
    )
    assert any(
        e["op"] == "console"
        and e["actor"] == alternate_id
        and e["outcome"] == "wrong_scope"
        for e in events
    )
    assert any(
        e["op"] == "revoke"
        and e["actor"] == "admin"
        and e["task"] == "f" * 32
        and e["outcome"] == "unknown_task"
        for e in events
    )
    foreign_events = api(admin, "audit", tenant="b")["events"]
    assert [
        e["outcome"]
        for e in foreign_events
        if e["op"] == "revoke" and e["actor"] == "foreign-user"
    ] == ["unknown_task"]
    assert any(
        e["op"] == "timeline"
        and e["actor"] == "admin"
        and e["task"] == child
        and e["outcome"] == "unknown_task"
        for e in foreign_events
    )
    assert any(
        e["task"] == child and e["root_task"] == root and e["agent"] == alternate_id
        for e in events
    )
    assert agent not in str(events) and user not in str(events)
    assert all(e["tenant"] == "a" for e in events)
    print("PASS revocation, expiry, policy changes, identity disablement and audit")


def verify_langfuse(trace_id):
    """Direct lf-link readback for the manual l3-langfuse-check container.

    This check runs in a temporary container attached directly to
    ${project}_lf-link and performs GET /api/public/v2/observations. It is not
    the l3-serve path and does not exercise the POST-only forwarding proxy; the
    proxy deliberately never allows readback requests.
    """
    public, secret = load_config()
    with httpx.Client(
        trust_env=False,
        auth=(public, secret),
    ) as client:
        for _ in range(30):
            response = client.get(
                "http://langfuse:3000/api/public/v2/observations",
                params={"traceId": trace_id, "fields": "core,basic,io"},
            )
            items = response.raise_for_status().json()["data"]
            for item in items:
                if item["traceId"] == trace_id and item.get("name") == "l3.mcp.call":
                    assert not item.get("input") and not item.get("output")
                    print(
                        "PASS Langfuse readback",
                        trace_id,
                        item["name"],
                        item["type"],
                        "input/output empty",
                    )
                    return
            time.sleep(1)
    raise AssertionError("Langfuse observation missing")


if __name__ == "__main__":
    check()
