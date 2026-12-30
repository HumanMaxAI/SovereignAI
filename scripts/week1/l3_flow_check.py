#!/usr/bin/env python3
"""Live check for the three L3 ticket flows: delegation, refund approval, audit.

Runs against an already-started isolated ``l3-serve`` instance. The admin token
is read from ``L3_ADMIN`` so it never appears in the process arguments. All
identifiers carry a per-run tag so the script can be re-run against the same
persistent volume. Tokens are redacted from evidence output and are never
printed.

Usage:
    L3_ADMIN=... python3 scripts/week1/l3_flow_check.py \
        --base-url http://127.0.0.1:18093 \
        --evidence /path/to/flow-evidence.json
"""

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request


def valid_admin(value):
    """At least 32 visible ASCII characters (0x21-0x7E), without trimming."""
    return len(value) >= 32 and all(
        0x21 <= ord(char) <= 0x7E for char in value
    )


def redact(value):
    if isinstance(value, dict):
        return {
            key: ("<redacted>" if "token" in key.lower() else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class Client:
    def __init__(self, base_url, tracer):
        self.base_url = base_url.rstrip("/")
        self.tracer = tracer
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, token, method, path, payload=None, headers=None, step=""):
        data = None if payload is None else json.dumps(payload).encode()
        request_headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        }
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                status = response.status
                raw = response.read().decode()
        except urllib.error.HTTPError as error:
            status = error.code
            raw = error.read().decode()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = {"raw": raw[:200]}
        self.tracer.append(
            {
                "step": step,
                "method": method,
                "path": path,
                "request": redact(payload),
                "status": status,
                "response": redact(body),
            }
        )
        return status, body


class Flow:
    def __init__(self, client, admin, tag):
        self.client = client
        self.admin = admin
        self.tag = tag
        self.tenant = "acme-" + tag
        self.ids = {
            role: role + "-" + tag
            for role in ("alice", "bob", "support", "worker", "manager")
        }
        self.tickets = "case1-" + tag
        self.tokens = {}
        self.assertions = []
        self.tasks = {}
        self.actions = {}
        self.audit_events = []

    def expect(self, condition, description):
        if not condition:
            raise AssertionError(description)
        self.assertions.append(description)

    def api(self, token, op, step, expected=200, **args):
        status, body = self.client.request(
            token, "POST", "/v1/" + op, args, step=step
        )
        self.expect(
            status == expected, f"{op}: HTTP {status} == expected {expected}"
        )
        return body

    def rpc(self, token, method, params, step, expected=200):
        status, body = self.client.request(
            token,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Accept": "application/json, text/event-stream"},
            step=step,
        )
        self.expect(
            status == expected, f"{method}: HTTP {status} == expected {expected}"
        )
        return body.get("result") if isinstance(body, dict) else None

    def tool(self, token, name, step, **args):
        result = self.rpc(
            token,
            "tools/call",
            {"name": name, "arguments": args},
            step,
        )
        if result is None:
            return {"outcome": "error"}
        if result.get("isError"):
            return {"outcome": "invalid"}
        return result["structuredContent"]

    def run(self):
        admin = self.admin
        t = self.tenant
        ids = self.ids

        roles = {
            "alice": "user",
            "bob": "user",
            "support": "agent",
            "worker": "agent",
            "manager": "reviewer",
        }
        for role, api_role in roles.items():
            body = self.api(
                admin,
                "issue",
                f"issue {role}",
                tenant=t,
                id=ids[role],
                role=api_role,
                ttl=3600,
            )
            self.tokens[role] = body["token"]
        self.api(
            admin,
            "publish",
            "publish policy ceiling=500",
            tenant=t,
            enabled=True,
            ceiling=500,
        )
        self.api(
            admin,
            "ticket",
            "create synthetic ticket balance=2000",
            tenant=t,
            ticket=self.tickets,
            owner=ids["alice"],
            balance=2000,
        )

        # Flow 1: ticket delegation.
        denied = self.api(
            self.tokens["bob"],
            "delegate",
            "delegation by non-owner denied",
            expected=403,
            ticket=self.tickets,
            agent=ids["support"],
            ceiling=500,
            ttl=600,
        )
        self.expect(denied["detail"] == "out_of_scope", "non-owner delegation reason is out_of_scope")
        denied = self.api(
            self.tokens["alice"],
            "delegate",
            "delegation above policy ceiling denied",
            expected=403,
            ticket=self.tickets,
            agent=ids["support"],
            ceiling=501,
            ttl=600,
        )
        self.expect(denied["detail"] == "policy_denied", "over-ceiling delegation reason is policy_denied")
        task = self.api(
            self.tokens["alice"],
            "delegate",
            "delegate ticket to support agent",
            ticket=self.tickets,
            agent=ids["support"],
            ceiling=500,
            ttl=600,
        )
        self.tasks["delegated"] = task["task"]
        self.expect(task["outcome"] == "allowed", "delegation allowed")
        self.expect(task["revision"] == 1, "delegation pinned policy revision 1")
        tools = self.rpc(
            self.tokens["support"], "tools/list", {}, "support lists MCP tools"
        )
        self.expect(
            sorted(item["name"] for item in tools["tools"])
            == ["execute_refund", "invoke_resource", "propose_refund", "read_ticket"],
            "MCP exposes read_ticket, propose_refund, execute_refund, invoke_resource",
        )
        read = self.tool(
            self.tokens["support"], "read_ticket", "support reads delegated ticket", task=self.tasks["delegated"]
        )
        self.expect(read.get("outcome") == "allowed", "delegated read allowed")
        self.expect(read.get("balance") == 2000, "initial synthetic balance is 2000 cents")
        self.rpc(
            self.tokens["bob"],
            "tools/list",
            {},
            "user role rejected by MCP endpoint",
            expected=403,
        )
        wrong_agent = self.tool(
            self.tokens["worker"],
            "read_ticket",
            "non-delegated agent read denied",
            task=self.tasks["delegated"],
        )
        self.expect(
            wrong_agent.get("outcome") == "denied"
            and wrong_agent.get("reason") == "wrong_agent",
            "read by wrong agent denied with wrong_agent",
        )

        # Flow 2: simulated refund proposal, review and execution.
        over = self.tool(
            self.tokens["support"],
            "propose_refund",
            "propose refund above ceiling denied",
            task=self.tasks["delegated"],
            amount=501,
        )
        self.expect(
            over.get("outcome") == "denied" and over.get("reason") == "amount_denied",
            "over-ceiling proposal denied with amount_denied",
        )
        proposal = self.tool(
            self.tokens["support"],
            "propose_refund",
            "propose synthetic refund amount=300",
            task=self.tasks["delegated"],
            amount=300,
        )
        self.actions["refund"] = proposal["action"]
        self.expect(
            proposal.get("outcome") == "approval_required",
            "proposal returns approval_required",
        )
        queue = self.api(
            self.tokens["manager"], "queue", "manager views pending approvals"
        )
        self.expect(
            any(
                item["id"] == self.actions["refund"] and item["amount"] == 300
                for item in queue["pending"]
            ),
            "pending approval visible in reviewer queue",
        )
        self.api(
            self.tokens["alice"],
            "review",
            "owner cannot review own refund",
            expected=403,
            action=self.actions["refund"],
            approve=True,
        )
        review = self.api(
            self.tokens["manager"],
            "review",
            "manager approves refund",
            action=self.actions["refund"],
            approve=True,
        )
        self.expect(review["outcome"] == "approved", "manager approval returns approved")
        executed = self.tool(
            self.tokens["support"],
            "execute_refund",
            "support executes approved refund",
            action=self.actions["refund"],
        )
        self.expect(
            executed.get("outcome") == "executed" and executed.get("amount") == 300,
            "execute_refund returns executed amount 300",
        )
        replay = self.tool(
            self.tokens["support"],
            "execute_refund",
            "duplicate execute_refund denied",
            action=self.actions["refund"],
        )
        self.expect(
            replay.get("outcome") == "denied"
            and replay.get("reason") == "amount_denied",
            "replayed refund denied by remaining cumulative task ceiling (no double debit)",
        )
        after = self.tool(
            self.tokens["support"],
            "read_ticket",
            "balance after refund",
            task=self.tasks["delegated"],
        )
        self.expect(after.get("balance") == 1700, "balance is 1700 after simulated refund")

        # Flow 3: audit trail and pagination.
        audit = self.api(admin, "audit", "audit tenant from seq 0", tenant=t, after=0)
        events = audit["events"]
        self.audit_events = events
        self.expect(len(events) >= 10, "audit contains the expected decision chain")
        self.expect(
            [event["seq"] for event in events] == sorted(event["seq"] for event in events),
            "audit events are ordered by ascending seq",
        )
        self.expect(
            all(event["tenant"] == t for event in events),
            "audit is scoped to the test tenant",
        )
        executed_events = [
            event
            for event in events
            if event["outcome"] == "executed" and event["op"] == "execute"
        ]
        self.expect(len(executed_events) == 1, "exactly one executed audit event")
        executed_event = executed_events[0]
        self.expect(
            executed_event["actor"] == ids["support"]
            and executed_event["owner"] == ids["alice"]
            and executed_event["agent"] == ids["support"]
            and executed_event["amount"] == 300
            and executed_event["ticket"] == self.tickets
            and executed_event["action"] == self.actions["refund"]
            and executed_event["task"] == self.tasks["delegated"],
            "executed event correlates actor, owner, agent, ticket, action and amount",
        )
        outcomes = {(event["op"], event["outcome"]) for event in events}
        for pair in (
            ("delegate", "allowed"),
            ("propose", "approval_required"),
            ("review", "approved"),
            ("execute", "executed"),
            ("execute", "amount_denied"),
            ("review", "wrong_role"),
            ("delegate", "out_of_scope"),
            ("delegate", "policy_denied"),
            ("propose", "amount_denied"),
        ):
            self.expect(pair in outcomes, f"audit contains {pair[0]} -> {pair[1]}")
        serialized = json.dumps(events)
        self.expect(
            all(token not in serialized for token in self.tokens.values()),
            "audit records contain no issued tokens",
        )
        self.expect(
            self.admin not in serialized, "audit records contain no admin credential"
        )
        page = self.api(
            admin,
            "audit",
            "audit pagination after first seq",
            tenant=t,
            after=events[0]["seq"],
        )["events"]
        self.expect(
            [event["seq"] for event in page] == [event["seq"] for event in events[1:]],
            "audit pagination with after=first seq returns remaining events",
        )
        return events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18093")
    parser.add_argument("--tag", default=None)
    parser.add_argument("--evidence", default=None)
    parser.add_argument("--audit-output", default=None)
    parser.add_argument("--project", default=os.environ.get("WEEK1_PROJECT", ""))
    args = parser.parse_args()
    admin = os.environ.get("L3_ADMIN", "")
    if not valid_admin(admin):
        print(
            "ERROR: L3_ADMIN must have at least 32 visible ASCII characters (0x21 to 0x7E); nothing was changed",
            file=sys.stderr,
        )
        return 2
    tag = args.tag or secrets.token_hex(3)
    started = time.time()
    tracer = []
    client = Client(args.base_url, tracer)
    flow = Flow(client, admin, tag)
    try:
        flow.run()
    except Exception as error:
        evidence = {
            "ok": False,
            "error": str(error),
            "base_url": args.base_url,
            "tenant": flow.tenant,
            "tag": tag,
            "duration_seconds": round(time.time() - started, 3),
            "steps": tracer,
            "assertions": flow.assertions,
        }
        if args.evidence:
            with open(args.evidence, "w", encoding="utf-8") as handle:
                json.dump(evidence, handle, ensure_ascii=False, indent=2)
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    evidence = {
        "ok": True,
        "base_url": args.base_url,
        "tenant": flow.tenant,
        "tag": tag,
        "project": args.project or None,
        "duration_seconds": round(time.time() - started, 3),
        "task": flow.tasks["delegated"],
        "action": flow.actions["refund"],
        "assertions": flow.assertions,
        "steps": tracer,
        "audit_events": flow.audit_events,
    }
    if args.evidence:
        with open(args.evidence, "w", encoding="utf-8") as handle:
            json.dump(evidence, handle, ensure_ascii=False, indent=2)
    if args.audit_output:
        with open(args.audit_output, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "tenant": flow.tenant,
                    "events": flow.audit_events,
                },
                handle,
                ensure_ascii=False,
                indent=2,
            )
    print("PASS 流程 1 工单委托：非所有者/超限被拒，委托成功，Agent 可读取合成工单余额 2000 分")
    print("PASS 流程 2 模拟退款审批：501 分超限被拒，300 分提案→管理员队列→经理批准→执行，余额 1700 分，重放被拒")
    print(f"PASS 流程 3 审计：{len(flow.audit_events)} 条决策记录，seq 升序、租户隔离、执行事件关联完整、无令牌泄露")
    print(f"PASS 共 {len(flow.assertions)} 项断言，耗时 {evidence['duration_seconds']} 秒，tenant={flow.tenant}")
    if args.evidence:
        print(f"证据已保存：{args.evidence}")
    if args.audit_output:
        print(f"审计记录已保存：{args.audit_output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
