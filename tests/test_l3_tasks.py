import asyncio
import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import secrets
import signal
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from unittest.mock import Mock, patch

from l3_entry import fake_l3_entry

FAKE_DOCKER_CIDFILE_SNIPPET = """if [ "$1" = "run" ]; then
  prev=
  cidfile=
  name=
  for arg in "$@"; do
    if [ "$prev" = "--cidfile" ]; then cidfile=$arg; fi
    if [ "$prev" = "--name" ]; then name=$arg; fi
    prev=$arg
  done
  if [ -n "$cidfile" ] && [ -n "$name" ]; then
    printf 'cid-%s\\n' "$name" > "$cidfile"
  fi
fi
"""

FAKE_DOCKER_LOG_SNIPPET = """fake_log_line() {
  lock="${DOCKER_FAKE_LOG}.lock"
  n=0
  while ! mkdir "$lock" 2>/dev/null; do
    n=$((n + 1))
    if [ "$n" -ge 2000 ]; then
      rm -rf "$lock" 2>/dev/null || true
      break
    fi
    sleep 0.005
  done
  printf '%s\\n' "$*" >> "$DOCKER_FAKE_LOG"
  rmdir "$lock" 2>/dev/null || true
}
fake_log_line "$*"
"""

ROOT = Path(__file__).resolve().parents[1]
with patch.object(
    sys,
    "path",
    [str(ROOT / "control-plane/tasks"), str(ROOT / "trust-engine"), *sys.path],
):
    import http_limits as http_limits_module
    import emergency_control as emergency_control_module
    import langfuse_config as langfuse_config_module
    import mcp_gateway as mcp_gateway_module
    import telemetry as telemetry_module
    from console_data import (
        DEFAULT_ACTION_LIMIT,
        DEFAULT_QUEUE_LIMIT,
        DEFAULT_TASK_LIMIT,
        MAX_ACTION_LIMIT,
        MAX_PAGE_OFFSET,
        MAX_QUEUE_LIMIT,
        MAX_TASK_LIMIT,
    )
    from http_limits import (
        BodyLimitMiddleware,
        InvalidJSON,
        MAX_API_BODY_BYTES,
        MAX_BODY_BYTES,
        MAX_MCP_BODY_BYTES,
        parse_json,
    )
    from registry import RegistryUnavailable
    from store import (
        CONTROL_OPERATION_BUDGET_SECONDS,
        MAX_PENDING_ACTIONS_PER_TASK,
        Store,
        _AGENT_SLOTS,
    )
    import store as store_module
    from timeline import timeline
    from volume_lock import LOCK_FILENAME, VolumeLockError


def bulk_insert_tasks(path, tenant, owner, count, agent="agent", ticket="case", revision=1):
    now = int(time.time())
    rows = [
        (
            f"b{index:031x}",
            tenant,
            owner,
            agent,
            ticket,
            500,
            revision,
            now + 3600,
            0,
        )
        for index in range(count)
    ]
    db = sqlite3.connect(path, timeout=5)
    try:
        with db:
            db.executemany(
                "INSERT OR IGNORE INTO tasks(id,tenant,owner,agent,ticket,ceiling,revision,expires,revoked) VALUES(?,?,?,?,?,?,?,?,?)",
                rows,
            )
    finally:
        db.close()


class FakeMCPTransport:
    def __init__(self):
        self.requests = []

        async def lifespan(app):
            yield

        self.router = types.SimpleNamespace(lifespan_context=lifespan)

    async def __call__(self, scope, receive, send):
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        self.requests.append((scope.get("path"), body))
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'{"jsonrpc":"2.0","id":1,"result":{}}',
            }
        )


class FakeMCPServer:
    def __init__(self, *args, **kwargs):
        self.tools = {}
        self.transport = None

    def tool(self, **kwargs):
        def decorate(function):
            self.tools[function.__name__] = function
            return function

        return decorate

    def streamable_http_app(self, **kwargs):
        self.transport = FakeMCPTransport()
        return self.transport


class _ServerLoader:
    def __init__(self, module):
        self.module = module

    def __enter__(self):
        return self.module

    def __exit__(self, *exc):
        shutdown = getattr(self.module, "shutdown_executors", None)
        if shutdown is not None:
            shutdown()
        return False


def load_server_module(path, extra_env=None):
    admin = secrets.token_urlsafe(32)
    fake_mcp = types.ModuleType("mcp")
    fake_server_pkg = types.ModuleType("mcp.server")
    fake_mcpserver = types.ModuleType("mcp.server.mcpserver")
    fake_mcpserver.MCPServer = FakeMCPServer
    fake_mcp.server = fake_server_pkg
    fake_server_pkg.mcpserver = fake_mcpserver
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "L3_ADMIN",
            "L3_REGISTRY_DSN",
            "L3_REGISTRY_PROJECT",
            "L3_AGENT_CONCURRENCY",
            "L3_DB",
            "L3_MCP_KEY",
            "L3_LF_PUBLIC_KEY",
            "L3_LF_SECRET_KEY",
        )
    }
    env.update(L3_ADMIN=admin, L3_DB=str(Path(path) / "server-ledger.sqlite"))
    if extra_env:
        for key, value in extra_env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    spec = importlib.util.spec_from_file_location(
        f"l3_test_server_{secrets.token_hex(4)}",
        ROOT / "control-plane/tasks/server.py",
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            "mcp": fake_mcp,
            "mcp.server": fake_server_pkg,
            "mcp.server.mcpserver": fake_mcpserver,
        },
    ), patch.dict(os.environ, env, clear=True), patch.object(
        sys, "path", [str(ROOT / "control-plane/tasks"), str(ROOT / "trust-engine"), *sys.path]
    ):
        spec.loader.exec_module(module)
    return _ServerLoader(module)


def http_scope(method, path, headers=()):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (key.lower().encode(), value.encode()) for key, value in headers
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


def call_app(
    app,
    method,
    path,
    headers=(),
    body=b"",
    messages=None,
    receive=None,
    timeout=5,
):
    sent = []

    async def run():
        if receive is not None:
            recv = receive
        else:
            pending = (
                list(messages)
                if messages is not None
                else [{"type": "http.request", "body": body, "more_body": False}]
            )

            async def recv():
                if pending:
                    return pending.pop(0)
                return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await app(http_scope(method, path, headers), recv, send)

    asyncio.run(asyncio.wait_for(run(), timeout))
    status = next(
        (m["status"] for m in sent if m["type"] == "http.response.start"), None
    )
    payload = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, payload, sent


def call_app_with_ticks(app, method, path, headers=(), body=b""):
    sent = []

    async def scenario():
        pending = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if pending:
                return pending.pop(0)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        ticks = 0
        done = False

        async def ticker():
            nonlocal ticks
            while not done:
                ticks += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        try:
            await asyncio.sleep(0.02)
            await app(http_scope(method, path, headers), receive, send)
        finally:
            done = True
            await task
        return ticks

    ticks = asyncio.run(asyncio.wait_for(scenario(), 5))
    status = next(
        (m["status"] for m in sent if m["type"] == "http.response.start"), None
    )
    payload = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, payload, ticks


class TaskFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.sqlite"
        self.admin = secrets.token_urlsafe(32)
        self.db = Store(self.path, self.admin)
        self.run_op = self.db.run
        self.run_op(self.admin, "publish", tenant="org", enabled=True, ceiling=500)
        for role in ("agent", "user", "reviewer"):
            token = self.run_op(
                self.admin, "issue", id=role, tenant="org", role=role, ttl=3600
            )["token"]
            setattr(self, role, token)
        self.run_op(
            self.admin,
            "ticket",
            tenant="org",
            ticket="case",
            owner="user",
            balance=1000,
        )
        self.task = self.run_op(
            self.user, "delegate", agent="agent", ticket="case", ceiling=500, ttl=900
        )["task"]

    def approve(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=300)[
            "action"
        ]
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=action, approve=True)[
                "outcome"
            ],
            "approved",
        )
        return action


class TaskPolicy(TaskFixture):
    def test_separate_approvals_share_budget(self):
        actions = [self.approve(), self.approve()]
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(
                    lambda action: self.run_op(self.agent, "execute", action=action)[
                        "outcome"
                    ],
                    actions,
                )
            )
        self.assertCountEqual(results, ["executed", "denied"])
        db = Store(self.path, self.admin)
        self.assertEqual(db.run(self.agent, "read", task=self.task)["balance"], 700)
        self.assertEqual(
            db.run(self.agent, "execute", action=actions[0])["outcome"], "denied"
        )

    def test_approval_expires_before_task(self):
        action = self.approve()
        with patch("time.time", return_value=time.time() + 310):
            self.assertEqual(
                self.run_op(self.agent, "execute", action=action)["reason"],
                "approval_inactive",
            )
            self.assertEqual(
                self.run_op(self.agent, "read", task=self.task)["balance"], 1000
            )

    def test_disable_owner(self):
        action = self.approve()
        self.run_op(self.admin, "disable", tenant="org", id="user")
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "inactive_identity",
        )
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.task)["outcome"], "denied"
        )

    def test_policy_rollback_does_not_restore_grant(self):
        action = self.approve()
        for enabled in (False, True):
            self.run_op(
                self.admin, "publish", tenant="org", enabled=enabled, ceiling=500
            )
            self.assertEqual(
                self.run_op(self.agent, "execute", action=action)["reason"],
                "inactive_policy",
            )


class BindingTests(TaskFixture):
    def setUp(self):
        super().setUp()
        from unittest.mock import Mock

        self.db = Store(self.path, self.admin, Mock())
        self.run_op = self.db.run
        self.db.registry.lookup.return_value = "key1"

    def bind(self):
        self.agent = self.run_op(
            self.admin, "rebind", tenant="org", id="agent", key_alias="support", ttl=300
        )["token"]
        self.task = self.run_op(
            self.user, "delegate", agent="agent", ticket="case", ceiling=500, ttl=200
        )["task"]

    def test_rebind_invalidates_local_grants(self):
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.task)["reason"], "missing_binding"
        )
        prior = self.agent
        old_task = self.task
        self.bind()
        self.assertEqual(
            self.run_op(prior, "read", task=self.task)["reason"], "unauthenticated"
        )
        self.assertEqual(
            self.run_op(self.agent, "read", task=old_task)["reason"], "inactive_task"
        )

    def test_alias_reuse_requires_new_grant(self):
        self.bind()
        action = self.approve()
        self.db.registry.lookup.return_value = "key2"
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "binding_changed",
        )
        self.bind()
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"], "inactive_task"
        )
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.task)["balance"], 1000
        )

    def test_registry_outage_fails_closed(self):
        from registry import RegistryUnavailable

        self.bind()
        action = self.approve()
        self.db.registry.lookup.side_effect = RegistryUnavailable
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "registry_unavailable",
        )
        offline = Store(self.path, self.admin)
        self.assertEqual(
            offline.run(self.agent, "execute", action=action)["reason"],
            "registry_unavailable",
        )
        self.assertEqual(
            offline.run(self.user, "revoke", task=self.task)["outcome"], "allowed"
        )

    def test_missing_configuration_does_not_restore_standalone_access(self):
        offline = Store(self.path, self.admin)
        self.assertEqual(
            offline.run(self.agent, "read", task=self.task)["reason"], "missing_binding"
        )
        self.assertEqual(
            offline.run(
                self.admin, "issue", id="another", role="agent", tenant="org", ttl=60
            )["reason"],
            "missing_binding",
        )

    def test_admin_rebind_cascades_revocation_to_descendants(self):
        self.run_op(
            self.admin,
            "publish",
            tenant="org",
            enabled=True,
            ceiling=500,
            delegates=["a2"],
        )
        a2 = self.run_op(
            self.admin,
            "issue",
            tenant="org",
            id="a2",
            role="agent",
            key_alias="a2",
            ttl=600,
        )["token"]
        self.bind()
        root = self.run_op(
            self.user,
            "delegate",
            agent="agent",
            ticket="case",
            ceiling=500,
            ttl=200,
            delegates=["a2"],
        )["task"]
        child = self.run_op(
            self.agent,
            "subdelegate",
            task=root,
            agent="a2",
            ceiling=300,
            ttl=100,
        )["task"]
        action = self.run_op(a2, "propose", task=child, amount=100)["action"]
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=action, approve=True)[
                "outcome"
            ],
            "approved",
        )
        self.assertEqual(
            self.run_op(self.admin, "revoke", tenant="org", task=child)["reason"],
            "wrong_owner",
        )
        current = self.run_op(
            self.admin, "rebind", tenant="org", id="a2", key_alias="a2", ttl=300
        )["token"]
        self.assertEqual(
            self.run_op(a2, "read", task=child)["reason"], "unauthenticated"
        )
        self.assertEqual(
            self.run_op(current, "read", task=child)["reason"], "inactive_task"
        )
        self.assertEqual(
            self.run_op(current, "execute", action=action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.agent, "read", task=root)["outcome"], "allowed"
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertTrue(
            any(
                e["op"] == "rebind"
                and e["actor"] == "admin"
                and e["outcome"] == "allowed"
                for e in events
            )
        )


class ResourceTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.rule = {
            "name": "lookup",
            "owner": "user",
            "agent": "agent",
            "server_id": "docs",
            "tool": "query-docs",
            "arguments": {
                "id": "library",
                "nested": {"limit": 1, "languages": ["en", "zh"]},
            },
        }

    def publish(self, *rules):
        return self.run_op(
            self.admin,
            "publish",
            tenant="org",
            enabled=True,
            ceiling=0,
            resources=list(rules),
        )

    def delegate(self):
        return self.run_op(
            self.user,
            "delegate",
            agent="agent",
            ticket="case",
            ceiling=0,
            ttl=300,
            resources=["lookup"],
        )

    def test_owner_and_agent_constraints(self):
        for rule in (dict(self.rule, owner="other"), dict(self.rule, agent="other")):
            self.publish(rule)
            self.assertEqual(self.delegate()["reason"], "resource_denied")

    def test_versioned_resources(self):
        self.assertEqual(
            self.publish(self.rule, self.rule)["reason"], "duplicate_resource"
        )
        self.assertEqual(self.publish(self.rule)["revision"], 2)
        versions = self.run_op(self.admin, "policies", tenant="org")["policies"]
        self.assertEqual(versions[0]["resources"], [self.rule])
        task = self.delegate()["task"]
        self.publish(dict(self.rule, server_id="other"))
        self.assertEqual(
            self.run_op(
                self.agent,
                "invoke",
                task=task,
                resource="lookup",
                arguments=self.rule["arguments"],
            )["reason"],
            "inactive_policy",
        )

    def test_exact_typed_arguments(self):
        self.publish(self.rule)
        task = self.delegate()["task"]

        def invoke(args):
            return self.run_op(
                self.agent, "invoke", task=task, resource="lookup", arguments=args
            )

        for value in (True, 1.0, "1", 2):
            self.assertEqual(
                invoke(
                    {
                        "id": "library",
                        "nested": {"limit": value, "languages": ["en", "zh"]},
                    }
                )["reason"],
                "arguments_denied",
            )
        result = invoke(
            {"nested": {"languages": ["en", "zh"], "limit": 1}, "id": "library"}
        )
        self.assertEqual(
            result["payload"],
            {
                "server_id": "docs",
                "name": "query-docs",
                "arguments": self.rule["arguments"],
            },
        )
        self.db.finish_call(result["call_id"], True)
        event = self.run_op(self.admin, "audit", tenant="org", after=0)["events"][-1]
        self.assertEqual(event["action"], result["call_id"])
        self.assertEqual(event["tool_status"], "succeeded")
        self.assertNotIn("arguments", event)

    def test_revoke_blocks_new_calls_without_aborting_in_flight(self):
        self.publish(self.rule)
        task = self.delegate()["task"]
        result = self.run_op(
            self.agent,
            "invoke",
            task=task,
            resource="lookup",
            arguments=self.rule["arguments"],
        )
        self.assertEqual(result["outcome"], "allowed")
        call_id = result["call_id"]
        self.assertEqual(
            self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
        )
        self.assertEqual(
            self.run_op(
                self.agent,
                "invoke",
                task=task,
                resource="lookup",
                arguments=self.rule["arguments"],
            )["reason"],
            "inactive_task",
        )
        # The already-authorized downstream call may still complete after revoke.
        self.db.finish_call(call_id, True, 12)
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        event = next(
            e for e in events if e["op"] == "invoke" and e["action"] == call_id
        )
        self.assertEqual(event["outcome"], "allowed")
        self.assertEqual(event["tool_status"], "succeeded")


class DelegationTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.tokens = {"agent": self.agent}
        for uid in ("a2", "a3", "a4", "a5", "other"):
            self.tokens[uid] = self.run_op(
                self.admin, "issue", tenant="org", id=uid, role="agent", ttl=3600
            )["token"]
        self.agent_ids = ["a2", "a3", "a4", "a5"]
        self.run_op(
            self.admin,
            "publish",
            tenant="org",
            enabled=True,
            ceiling=500,
            delegates=self.agent_ids,
        )
        self.root = self.root_task(self.agent_ids)

    def root_task(self, delegates):
        return self.run_op(
            self.user,
            "delegate",
            ticket="case",
            agent="agent",
            ceiling=500,
            ttl=120,
            delegates=delegates,
        )

    def child(self, parent, caller, agent, delegates=(), amount=400):
        return self.run_op(
            self.tokens[caller],
            "subdelegate",
            task=parent["task"],
            agent=agent,
            ceiling=amount,
            ttl=600,
            delegates=delegates,
        )

    def refund(self, task, agent):
        action = self.run_op(
            self.tokens[agent], "propose", task=task["task"], amount=300
        )["action"]
        self.run_op(self.reviewer, "review", action=action, approve=True)
        return action

    def test_narrow_scope_and_depth(self):
        self.assertEqual(self.root_task(["other"])["reason"], "delegation_denied")
        limited = self.root_task(["a2"])
        self.assertEqual(
            self.child(limited, "agent", "a2", ["a3"])["reason"], "delegation_denied"
        )
        self.assertEqual(
            self.child(limited, "agent", "a3")["reason"], "delegation_denied"
        )
        self.assertEqual(
            self.child(limited, "agent", "a2", amount=501)["reason"], "amount_denied"
        )
        second = self.child(self.root, "agent", "a2", ["a3", "a4", "a5"])
        self.assertEqual(
            self.child(second, "a2", "agent")["reason"], "delegation_cycle"
        )
        third = self.child(second, "a2", "a3", ["a4", "a5"])
        fourth = self.child(third, "a3", "a4", ["a5"])
        self.assertEqual(fourth["expires"], self.root["expires"])
        self.assertEqual(self.child(fourth, "a4", "a5")["reason"], "delegation_depth")
        with patch("time.time", return_value=self.root["expires"]):
            self.assertEqual(
                self.run_op(self.tokens["a4"], "read", task=fourth["task"])["reason"],
                "inactive_task",
            )

    def test_shared_ceiling_across_branches(self):
        left = self.child(self.root, "agent", "a2", ["a4"])
        leaf = self.child(left, "a2", "a4")
        right = self.child(self.root, "agent", "a3")
        approved = [
            (name, self.refund(task, name))
            for name, task in [("a4", leaf), ("a3", right)]
        ]
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(
                pool.map(
                    lambda pair: self.run_op(
                        self.tokens[pair[0]], "execute", action=pair[1]
                    )["outcome"],
                    approved,
                )
            )
        self.assertCountEqual(outcomes, ["executed", "denied"])
        reopened = Store(self.path, self.admin)
        self.assertEqual(
            reopened.run(self.agent, "read", task=self.root["task"])["balance"], 700
        )
        self.assertEqual(
            reopened.run(self.agent, "propose", task=self.root["task"], amount=201)[
                "reason"
            ],
            "amount_denied",
        )
        events = reopened.run(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertTrue(
            any(
                e["task"] == leaf["task"]
                and e["parent_task"] == left["task"]
                and e["root_task"] == self.root["task"]
                for e in events
            )
        )

    def test_revoke_only_one_branch(self):
        left = self.child(self.root, "agent", "a2", ["a4"])
        leaf = self.child(left, "a2", "a4")
        action = self.refund(leaf, "a4")
        right = self.child(self.root, "agent", "a3")
        self.assertEqual(
            self.run_op(self.tokens["a3"], "revoke", task=left["task"])["outcome"],
            "denied",
        )
        self.assertEqual(
            self.run_op(self.agent, "revoke", task=left["task"])["outcome"], "allowed"
        )
        self.assertEqual(
            self.run_op(self.tokens["a4"], "execute", action=action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.tokens["a3"], "read", task=right["task"])["balance"], 1000
        )

    def test_agent_child_revoke_is_repeatable_and_survives_reopen(self):
        # An Agent may revoke a directly issued subtree, and repeating that
        # revoke returns allowed.
        left = self.child(self.root, "agent", "a2", ["a4"])
        leaf = self.child(left, "a2", "a4")
        action = self.refund(leaf, "a4")
        right = self.child(self.root, "agent", "a3")
        for _ in range(2):
            self.assertEqual(
                self.run_op(self.agent, "revoke", task=left["task"])["outcome"],
                "allowed",
            )
        reopened = Store(self.path, self.admin)
        self.assertEqual(
            reopened.run(self.tokens["a4"], "execute", action=action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            reopened.run(self.tokens["a4"], "read", task=leaf["task"])["reason"],
            "inactive_task",
        )
        self.assertEqual(
            reopened.run(self.tokens["a3"], "read", task=right["task"])["balance"],
            1000,
        )
        events = reopened.run(self.admin, "audit", tenant="org", after=0)["events"]
        revokes = [
            e for e in events if e["op"] == "revoke" and e["task"] == left["task"]
        ]
        self.assertEqual([e["outcome"] for e in revokes], ["allowed", "allowed"])
        self.assertTrue(all(e["actor"] == "agent" for e in revokes))

    def test_disable_intermediate_identity(self):
        second = self.child(self.root, "agent", "a2", ["a3"])
        leaf = self.child(second, "a2", "a3")
        self.run_op(self.tokens["a3"], "propose", task=leaf["task"], amount=100)
        self.run_op(self.admin, "disable", tenant="org", id="a2")
        self.assertEqual(self.run_op(self.reviewer, "queue")["pending"], [])
        self.assertEqual(
            self.run_op(self.tokens["a3"], "read", task=leaf["task"])["outcome"],
            "denied",
        )

    def test_admin_disable_invalidates_entire_chain_and_cannot_revoke(self):
        self.assertEqual(
            self.run_op(self.admin, "revoke", tenant="org", task=self.root["task"])[
                "reason"
            ],
            "wrong_owner",
        )
        left = self.child(self.root, "agent", "a2", ["a3"])
        leaf = self.child(left, "a2", "a3")
        pending = self.run_op(
            self.tokens["a3"], "propose", task=leaf["task"], amount=100
        )["action"]
        action = self.refund(leaf, "a3")
        right = self.child(self.root, "agent", "a4")
        right_action = self.refund(right, "a4")
        self.assertEqual(
            self.run_op(self.admin, "disable", tenant="org", id="agent")["outcome"],
            "allowed",
        )
        for uid, task in (("a2", left), ("a3", leaf), ("a4", right)):
            self.assertEqual(
                self.run_op(self.tokens[uid], "read", task=task["task"])["reason"],
                "inactive_task",
            )
        self.assertEqual(
            self.run_op(self.tokens["a3"], "execute", action=action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.tokens["a4"], "execute", action=right_action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.tokens["a3"], "propose", task=leaf["task"], amount=100)[
                "reason"
            ],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=pending, approve=True)[
                "reason"
            ],
            "inactive_task",
        )
        self.assertEqual(self.run_op(self.reviewer, "queue")["pending"], [])
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.root["task"])["reason"],
            "unauthenticated",
        )
        snapshot = self.run_op(self.admin, "console", tenant="org")
        revoked = {task["id"] for task in snapshot["tasks"] if task["revoked"]}
        self.assertTrue(
            {
                self.root["task"],
                left["task"],
                leaf["task"],
                right["task"],
            }
            <= revoked
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertTrue(
            any(e["op"] == "disable" and e["outcome"] == "allowed" for e in events)
        )

    def test_child_resource_requires_both_grants(self):
        parent = {
            "name": "docs",
            "agent": "agent",
            "owner": "user",
            "server_id": "manuals",
            "tool": "query",
            "arguments": {"id": 1},
        }
        child = dict(parent, name="child-docs", agent="a2")
        for change in (
            {"server_id": "untrusted"},
            {"tool": "edit"},
            {"arguments": {"id": 2}},
            {},
        ):
            self.run_op(
                self.admin,
                "publish",
                tenant="org",
                enabled=True,
                ceiling=0,
                delegates=["a2"],
                resources=[parent, dict(child, **change)],
            )
            root = self.run_op(
                self.user,
                "delegate",
                ticket="case",
                agent="agent",
                ceiling=0,
                ttl=300,
                delegates=["a2"],
                resources=["docs"],
            )
            result = self.run_op(
                self.agent,
                "subdelegate",
                task=root["task"],
                agent="a2",
                ceiling=0,
                ttl=200,
                resources=["child-docs"],
            )
            self.assertEqual(result["outcome"], "denied" if change else "allowed")


class TimelineTests(TaskFixture):
    def test_scope_cursor_and_excluded_fields(self):
        for _ in range(101):
            self.run_op(self.agent, "read", task=self.task)
        self.assertEqual(
            timeline(self.db, self.agent, "org", self.task)["reason"], "wrong_role"
        )
        self.assertEqual(
            timeline(self.db, self.admin, "other", self.task)["reason"], "unknown_task"
        )
        first = timeline(self.db, self.admin, "org", self.task)
        second = timeline(self.db, self.admin, "org", self.task, first["next_after"])
        self.assertEqual(len(first["events"]), 100)
        self.assertEqual(len(second["events"]), 3)
        self.assertIsNone(second["next_after"])
        events = first["events"] + second["events"]
        self.assertEqual(len({e["seq"] for e in events}), 103)
        self.assertFalse(
            {"fingerprint", "ticket", "amount", "arguments", "target"}
            & events[0].keys()
        )

    def test_evidence_failure_does_not_hide_local_history(self):
        from unittest.mock import Mock

        from registry import RegistryUnavailable

        rule = {
            "name": "clock",
            "agent": "agent",
            "owner": "user",
            "server_id": "clock",
            "tool": "utc_time",
            "arguments": {},
        }
        self.run_op(
            self.admin,
            "publish",
            tenant="org",
            enabled=True,
            ceiling=0,
            resources=[rule],
        )
        task = self.run_op(
            self.user,
            "delegate",
            agent="agent",
            ticket="case",
            ceiling=0,
            ttl=60,
            resources=["clock"],
        )["task"]
        action = self.run_op(
            self.agent,
            "invoke",
            task=task,
            resource="clock",
            arguments={},
            fingerprint="private",
        )["call_id"]
        self.db.finish_call(action, True, 17)
        self.db.report_export(action, "failed")
        self.db.registry = Mock()
        self.db.registry.evidence.side_effect = RegistryUnavailable
        result = timeline(self.db, self.admin, "org", task)
        self.db.registry.evidence.assert_called_once_with({action: "private"})
        self.assertNotIn("private", str(result))
        event = result["events"][-1]
        self.assertEqual(
            (event["tool_status"], event["gateway_status"], event["export_status"]),
            ("succeeded", "unavailable", "failed"),
        )
        self.assertEqual(event["elapsed_ms"], 17)


class PolicyPreviewTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.candidate = {
            "tenant": "org",
            "enabled": True,
            "ceiling": 200,
            "expected_revision": 1,
        }
        self.rule = {
            "name": "lookup",
            "owner": "user",
            "agent": "agent",
            "server_id": "docs",
            "tool": "query",
            "arguments": {"id": "private-argument"},
        }

    def test_preview_does_not_mutate_history_or_consume_approval(self):
        action = self.approve()
        before = self.run_op(self.admin, "audit", tenant="org", after=0)
        result = self.run_op(
            self.admin, "preview", **self.candidate, resources=[self.rule]
        )
        self.assertEqual(
            result["invalidated"],
            {
                "tasks": 1,
                "subtasks": 0,
                "resource_grants": 0,
                "pending": 0,
                "approved": 1,
            },
        )
        self.assertNotIn("private-argument", str(result))
        self.assertEqual(
            self.run_op(self.admin, "audit", tenant="org", after=0), before
        )
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["outcome"], "executed"
        )

    def test_access_scope_and_validators(self):
        self.assertEqual(
            self.run_op(self.user, "preview", **self.candidate)["reason"], "wrong_role"
        )
        result = self.run_op(
            self.admin, "preview", tenant="other", enabled=True, ceiling=300
        )
        self.assertEqual(result["base_revision"], 0)
        self.assertEqual(sum(result["invalidated"].values()), 0)
        for op in ("preview", "publish"):
            self.assertEqual(
                self.run_op(
                    self.admin, op, **self.candidate, resources=[self.rule, self.rule]
                )["reason"],
                "duplicate_resource",
            )

    def test_policy_diff_and_samples(self):
        self.run_op(
            self.admin,
            "publish",
            **self.candidate,
            resources=[self.rule, dict(self.rule, name="hidden")],
            delegates=["agent2"],
        )
        request = {"owner": "user", "agent": "agent", "resources": ["lookup"]}
        preview = self.run_op(
            self.admin,
            "preview",
            tenant="org",
            enabled=True,
            ceiling=500,
            resources=[
                dict(self.rule, arguments={"id": "updated"}),
                dict(self.rule, name="new"),
            ],
            samples=[
                request,
                dict(request, resources=["hidden"]),
                dict(request, ceiling=400),
                dict(request, delegates=["agent2"]),
            ],
        )
        self.assertEqual(
            preview["resources"],
            {"added": ["new"], "removed": ["hidden"], "changed": ["lookup"]},
        )
        self.assertEqual(preview["delegates"]["removed"], ["agent2"])
        self.assertEqual(
            [s["after"] for s in preview["simulations"]],
            ["policy_allows", "resource_denied", "policy_allows", "delegation_denied"],
        )
        self.assertEqual(preview["simulations"][2]["before"], "policy_denied")
        self.assertNotIn("updated", str(preview))

    def test_version_conflict_is_atomic(self):
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(
                    lambda _: self.run_op(self.admin, "publish", **self.candidate),
                    range(2),
                )
            )
        self.assertCountEqual(
            [result.get("reason", result["outcome"]) for result in results],
            ["revision_conflict", "allowed"],
        )
        self.assertEqual(
            self.run_op(self.admin, "preview", **self.candidate)["reason"],
            "revision_conflict",
        )
        self.assertEqual(
            len(self.run_op(self.admin, "policies", tenant="org")["policies"]), 2
        )

    def test_nested_and_revoked_counts(self):
        self.run_op(
            self.admin, "issue", id="child", role="agent", tenant="org", ttl=300
        )
        self.run_op(self.admin, "publish", **self.candidate, delegates=["child"])
        root = self.run_op(
            self.user,
            "delegate",
            ticket="case",
            agent="agent",
            ceiling=200,
            ttl=200,
            delegates=["child"],
        )["task"]
        child = self.run_op(
            self.agent, "subdelegate", task=root, agent="child", ceiling=100, ttl=120
        )["task"]
        token = self.run_op(self.admin, "rotate", id="child", tenant="org", ttl=300)[
            "token"
        ]
        self.run_op(token, "propose", task=child, amount=50)

        def affected():
            return self.run_op(
                self.admin, "preview", tenant="org", enabled=False, ceiling=0
            )["invalidated"]

        self.assertEqual(
            affected(),
            {
                "tasks": 2,
                "subtasks": 1,
                "pending": 1,
                "approved": 0,
                "resource_grants": 0,
            },
        )
        self.run_op(self.user, "revoke", task=root)
        self.assertEqual(sum(affected().values()), 0)


class ConsoleScope(TaskFixture):
    def test_snapshot_isolation(self):
        def snapshot(key, tenant="org"):
            return self.run_op(key, "console", tenant=tenant)

        other = self.run_op(
            self.admin, "issue", tenant="org", role="user", id="other", ttl=300
        )["token"]
        for key in (self.agent, "invalid"):
            self.assertEqual(snapshot(key)["outcome"], "denied")
        for key in (self.user, self.reviewer):
            self.assertEqual(snapshot(key, "another")["outcome"], "denied")
            self.assertTrue(
                {"identities", "events", "policies"}.isdisjoint(snapshot(key))
            )
        self.assertEqual(snapshot(other)["tickets"], [])
        self.assertEqual(snapshot(other)["tasks"], [])
        self.assertEqual(snapshot(self.user)["tasks"][0]["id"], self.task)
        self.assertNotIn("tickets", snapshot(self.reviewer))
        self.assertEqual(snapshot(self.admin, "another")["identities"], [])
        data = snapshot(self.admin)
        self.assertEqual(data, snapshot(self.admin) | {"now": data["now"]})
        for identity in data["identities"]:
            self.assertEqual(
                set(identity), {"id", "role", "disabled", "expires", "alias"}
            )
        self.run_op(self.admin, "disable", id="user", tenant="org")
        self.assertEqual(snapshot(self.user)["outcome"], "denied")

    def test_task_list_limit_and_truncation(self):
        self.assertEqual(self.run_op(self.user, "console", tenant="org")["task_limit"], DEFAULT_TASK_LIMIT)
        before = self.run_op(self.user, "console", tenant="org")
        self.assertEqual(len(before["tasks"]), 1)
        self.assertFalse(before["tasks_truncated"])
        newest = self.run_op(
            self.user, "delegate", agent="agent", ticket="case", ceiling=500, ttl=900
        )["task"]
        limited = self.run_op(self.user, "console", tenant="org", limit=1)
        self.assertEqual([row["id"] for row in limited["tasks"]], [newest])
        self.assertEqual(limited["task_limit"], 1)
        self.assertTrue(limited["tasks_truncated"])
        full = self.run_op(self.user, "console", tenant="org", limit=MAX_TASK_LIMIT)
        self.assertEqual(len(full["tasks"]), 2)
        self.assertFalse(full["tasks_truncated"])
        for bad in (0, MAX_TASK_LIMIT + 1, -1, True, "2", 1.5):
            with self.subTest(bad=bad):
                self.assertEqual(
                    self.run_op(self.user, "console", tenant="org", limit=bad)["reason"],
                    "invalid_arguments",
                )


class LockContentionTests(TaskFixture):
    def hold_read(self, held, release):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("BEGIN")
            db.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
            held.set()
            release.wait(10)
            db.execute("ROLLBACK")
        finally:
            db.close()

    def run_while_read_transaction_held(self, operation, duration):
        held = threading.Event()
        release = threading.Event()
        holder = threading.Thread(
            target=self.hold_read, args=(held, release), daemon=True
        )
        holder.start()
        self.assertTrue(held.wait(2))
        box = {}

        def run():
            try:
                box["result"] = operation()
            except Exception as error:
                box["error"] = error

        started = time.monotonic()
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        time.sleep(duration)
        release.set()
        worker.join(timeout=duration + 5)
        holder.join(timeout=5)
        elapsed = time.monotonic() - started
        self.assertFalse(worker.is_alive())
        self.assertFalse(holder.is_alive())
        return box, elapsed

    def new_task(self):
        return self.run_op(
            self.user,
            "delegate",
            agent="agent",
            ticket="case",
            ceiling=500,
            ttl=900,
        )["task"]

    def prepare_actions(self, task):
        action = self.run_op(self.agent, "propose", task=task, amount=300)["action"]
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=action, approve=True)[
                "outcome"
            ],
            "approved",
        )
        pending = self.run_op(self.agent, "propose", task=task, amount=100)["action"]
        return action, pending

    def assert_revoke_immediate(self, task, action, pending):
        self.assertEqual(
            self.run_op(self.agent, "read", task=task)["reason"], "inactive_task"
        )
        self.assertEqual(
            self.run_op(self.agent, "propose", task=task, amount=10)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(
                self.agent, "invoke", task=task, resource="unknown", arguments={}
            )["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=pending, approve=True)[
                "reason"
            ],
            "inactive_task",
        )
        self.assertEqual(self.run_op(self.reviewer, "queue")["pending"], [])
        self.assertEqual(
            self.run_op(self.agent, "read", task=task)["reason"], "inactive_task"
        )

    def assert_disable_immediate(self, task, action, pending):
        self.assertEqual(
            self.run_op(self.agent, "read", task=task)["reason"], "unauthenticated"
        )
        self.assertEqual(
            self.run_op(self.agent, "propose", task=task, amount=10)["reason"],
            "unauthenticated",
        )
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "unauthenticated",
        )
        self.assertEqual(
            self.run_op(
                self.agent, "invoke", task=task, resource="unknown", arguments={}
            )["reason"],
            "unauthenticated",
        )
        review = self.run_op(self.reviewer, "review", action=pending, approve=True)
        self.assertEqual(review["outcome"], "denied")
        self.assertIn(review["reason"], ("inactive_identity", "inactive_task"))
        self.assertEqual(self.run_op(self.reviewer, "queue")["pending"], [])
        self.assertEqual(
            self.run_op(self.agent, "read", task=task)["reason"], "unauthenticated"
        )

    def assert_revoke_waits(self, duration):
        task = self.new_task()
        action, pending = self.prepare_actions(task)
        box, elapsed = self.run_while_read_transaction_held(
            lambda: self.run_op(self.user, "revoke", task=task), duration
        )
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["result"]["outcome"], "allowed")
        self.assertGreaterEqual(elapsed, duration - 0.1)
        self.assertLess(elapsed, duration + 3.0)
        self.assert_revoke_immediate(task, action, pending)

    def assert_disable_waits(self, duration):
        task = self.new_task()
        action, pending = self.prepare_actions(task)
        box, elapsed = self.run_while_read_transaction_held(
            lambda: self.run_op(self.admin, "disable", tenant="org", id="agent"),
            duration,
        )
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["result"]["outcome"], "allowed")
        self.assertGreaterEqual(elapsed, duration - 0.1)
        self.assertLess(elapsed, duration + 3.0)
        self.assert_disable_immediate(task, action, pending)

    def test_revoke_waits_for_0_4s_read_transaction(self):
        self.assert_revoke_waits(0.4)

    def test_revoke_waits_for_1_5s_read_transaction(self):
        self.assert_revoke_waits(1.5)

    def test_disable_waits_for_0_4s_read_transaction(self):
        self.assert_disable_waits(0.4)

    def test_disable_waits_for_1_5s_read_transaction(self):
        self.assert_disable_waits(1.5)

    def _run_control_with_1_5s_reader_and_pending_writer(self, operation):
        hold = 1.5
        held = threading.Event()
        release = threading.Event()
        writer_ready = threading.Event()
        errors = []
        box = {}

        def reader():
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                db.execute("BEGIN")
                db.execute("SELECT count(*) FROM principals").fetchone()
                held.set()
                release.wait(hold + 5)
                db.execute("ROLLBACK")
            except Exception as error:
                errors.append(error)
            finally:
                db.close()

        def writer():
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE principals SET expires=expires WHERE tenant='org' AND id='agent'"
                )
                writer_ready.set()
                db.execute("COMMIT")
            except Exception as error:
                errors.append(error)
            finally:
                db.close()

        def operation_runner():
            try:
                box["result"] = operation()
            except Exception as error:
                box["error"] = error

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        self.assertTrue(held.wait(2))
        writer_thread = threading.Thread(target=writer, daemon=True)
        writer_thread.start()
        self.assertTrue(writer_ready.wait(2))
        # Let the writer reach the PENDING state while waiting to COMMIT.
        time.sleep(0.05)
        timer = threading.Timer(hold, release.set)
        timer.start()
        started = time.monotonic()
        worker = threading.Thread(target=operation_runner, daemon=True)
        worker.start()
        worker.join(timeout=hold + 5)
        elapsed = time.monotonic() - started
        timer.cancel()
        release.set()
        writer_thread.join(timeout=hold + 5)
        reader_thread.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["result"]["outcome"], "allowed")
        self.assertGreaterEqual(elapsed, hold - 0.3)
        self.assertLess(elapsed, 4.0)

    def test_revoke_succeeds_with_1_5s_reader_and_pending_writer(self):
        task = self.new_task()
        action, pending = self.prepare_actions(task)
        self._run_control_with_1_5s_reader_and_pending_writer(
            lambda: self.run_op(self.user, "revoke", task=task)
        )
        self.assert_revoke_immediate(task, action, pending)
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertTrue(
            any(
                event["op"] == "revoke"
                and event["actor"] == "user"
                and event["task"] == task
                and event["outcome"] == "allowed"
                for event in events
            )
        )

    def test_disable_succeeds_with_1_5s_reader_and_pending_writer(self):
        task = self.new_task()
        action, pending = self.prepare_actions(task)
        self._run_control_with_1_5s_reader_and_pending_writer(
            lambda: self.run_op(self.admin, "disable", tenant="org", id="agent")
        )
        self.assert_disable_immediate(task, action, pending)
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertTrue(
            any(
                event["op"] == "disable"
                and event["actor"] == "admin"
                and event["outcome"] == "allowed"
                for event in events
            )
        )

    def test_revoke_succeeds_with_6s_read_transaction(self):
        self.assertGreaterEqual(CONTROL_OPERATION_BUDGET_SECONDS, 6.0)
        self.assert_revoke_waits(6.0)

    def test_disable_succeeds_with_6s_read_transaction(self):
        self.assertGreaterEqual(CONTROL_OPERATION_BUDGET_SECONDS, 6.0)
        self.assert_disable_waits(6.0)

    def test_console_loops_do_not_fail_revoke_and_disable(self):
        # Acceptance scale: 60000 tasks are inserted directly into SQLite in
        # one transaction (no per-task API calls), while four /v1/console loops
        # use the same ordinary user credential.
        bulk_insert_tasks(self.path, "org", "user", 60000)
        for index in range(12):
            self.run_op(
                self.admin,
                "issue",
                tenant="other",
                id=f"victim-{index}",
                role="user",
                ttl=600,
            )
        tasks = [
            self.run_op(
                self.user,
                "delegate",
                agent="agent",
                ticket="case",
                ceiling=500,
                ttl=900,
            )["task"]
            for _ in range(12)
        ]
        stop = threading.Event()
        errors = []
        iterations = [0]
        lock = threading.Lock()

        def console_loop():
            while not stop.is_set():
                result = self.db.run(self.user, "console", tenant="org")
                if result.get("outcome") != "allowed":
                    with lock:
                        errors.append(result)
                    return
                with lock:
                    iterations[0] += 1

        threads = [threading.Thread(target=console_loop, daemon=True) for _ in range(4)]
        for thread in threads:
            thread.start()
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with lock:
                    if iterations[0] >= 4:
                        break
                time.sleep(0.01)
            disable_times = []
            revoke_times = []
            for index in range(12):
                started = time.monotonic()
                result = self.db.run(
                    self.admin, "disable", tenant="other", id=f"victim-{index}"
                )
                elapsed = time.monotonic() - started
                self.assertEqual(result["outcome"], "allowed", (index, result))
                self.assertLess(elapsed, 1.0, (index, elapsed))
                disable_times.append(elapsed)
            for index, task in enumerate(tasks):
                started = time.monotonic()
                result = self.db.run(self.user, "revoke", task=task)
                elapsed = time.monotonic() - started
                self.assertEqual(result["outcome"], "allowed", (index, result))
                self.assertLess(elapsed, 1.0, (index, elapsed))
                revoke_times.append(elapsed)
            with lock:
                self.assertGreater(iterations[0], 0)
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertLess(max(disable_times), 1.0)
        self.assertLess(max(revoke_times), 1.0)


class QueueAndPaginationTests(TaskFixture):
    def propose_many(self, count, task=None):
        task = task or self.task
        return [
            self.run_op(
                self.agent, "propose", task=task, amount=index + 1
            )["action"]
            for index in range(count)
        ]

    def test_queue_pagination_and_limits(self):
        action_ids = self.propose_many(5)
        newest_first = list(reversed(action_ids))
        default = self.run_op(self.reviewer, "queue")
        self.assertEqual([row["id"] for row in default["pending"]], newest_first)
        self.assertEqual(default["pending_limit"], DEFAULT_QUEUE_LIMIT)
        self.assertEqual(default["pending_offset"], 0)
        self.assertFalse(default["pending_truncated"])
        self.assertIsNone(default["pending_next_offset"])
        first = self.run_op(self.reviewer, "queue", limit=2, offset=0)
        self.assertEqual([row["id"] for row in first["pending"]], newest_first[:2])
        self.assertEqual(first["pending_limit"], 2)
        self.assertEqual(first["pending_offset"], 0)
        self.assertTrue(first["pending_truncated"])
        self.assertEqual(first["pending_next_offset"], 2)
        second = self.run_op(self.reviewer, "queue", limit=2, offset=2)
        self.assertEqual(
            [row["id"] for row in second["pending"]], newest_first[2:4]
        )
        self.assertTrue(second["pending_truncated"])
        self.assertEqual(second["pending_next_offset"], 4)
        last = self.run_op(self.reviewer, "queue", limit=2, offset=4)
        self.assertEqual([row["id"] for row in last["pending"]], newest_first[4:])
        self.assertFalse(last["pending_truncated"])
        self.assertIsNone(last["pending_next_offset"])
        empty = self.run_op(self.reviewer, "queue", limit=2, offset=10)
        self.assertEqual(empty["pending"], [])
        self.assertFalse(empty["pending_truncated"])
        self.assertIsNone(empty["pending_next_offset"])
        for bad in (0, MAX_QUEUE_LIMIT + 1, -1, True, "2", 1.5):
            with self.subTest(bad_limit=bad):
                self.assertEqual(
                    self.run_op(self.reviewer, "queue", limit=bad)["reason"],
                    "invalid_arguments",
                )
        for bad in (-1, MAX_PAGE_OFFSET + 1, True, "0", 1.5):
            with self.subTest(bad_offset=bad):
                self.assertEqual(
                    self.run_op(self.reviewer, "queue", offset=bad)["reason"],
                    "invalid_arguments",
                )

    def test_queue_is_read_only_and_does_not_wait_for_write_lock(self):
        self.propose_many(3)
        held = threading.Event()
        release = threading.Event()

        def hold_write_lock():
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE principals SET expires=expires WHERE tenant='org' AND id='agent'"
                )
                held.set()
                release.wait(5)
                db.execute("ROLLBACK")
            finally:
                db.close()

        holder = threading.Thread(target=hold_write_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(2))
        try:
            with patch.object(
                Store,
                "_connect_write",
                side_effect=AssertionError("queue must not open a write transaction"),
            ):
                started = time.monotonic()
                result = self.run_op(self.reviewer, "queue")
                elapsed = time.monotonic() - started
        finally:
            release.set()
            holder.join(timeout=5)
        self.assertEqual(result["outcome"], "allowed", result)
        self.assertEqual(len(result["pending"]), 3)
        self.assertLess(elapsed, 0.5)
        self.assertFalse(holder.is_alive())

    def test_console_actions_pagination_and_limits(self):
        action_ids = self.propose_many(5)
        newest_first = list(reversed(action_ids))
        default = self.run_op(self.admin, "console", tenant="org")
        self.assertEqual(
            [row["id"] for row in default["actions"]], newest_first
        )
        self.assertEqual(default["actions_limit"], DEFAULT_ACTION_LIMIT)
        self.assertEqual(default["actions_offset"], 0)
        self.assertFalse(default["actions_truncated"])
        self.assertIsNone(default["actions_next_offset"])
        first = self.run_op(
            self.admin,
            "console",
            tenant="org",
            action_limit=2,
            action_offset=0,
        )
        self.assertEqual(
            [row["id"] for row in first["actions"]], newest_first[:2]
        )
        self.assertTrue(first["actions_truncated"])
        self.assertEqual(first["actions_next_offset"], 2)
        second = self.run_op(
            self.admin,
            "console",
            tenant="org",
            action_limit=2,
            action_offset=2,
        )
        self.assertEqual(
            [row["id"] for row in second["actions"]], newest_first[2:4]
        )
        self.assertTrue(second["actions_truncated"])
        self.assertEqual(second["actions_next_offset"], 4)
        last = self.run_op(
            self.admin,
            "console",
            tenant="org",
            action_limit=2,
            action_offset=4,
        )
        self.assertEqual(
            [row["id"] for row in last["actions"]], newest_first[4:]
        )
        self.assertFalse(last["actions_truncated"])
        self.assertIsNone(last["actions_next_offset"])
        empty = self.run_op(
            self.admin,
            "console",
            tenant="org",
            action_limit=2,
            action_offset=99,
        )
        self.assertEqual(empty["actions"], [])
        self.assertFalse(empty["actions_truncated"])
        review = self.run_op(
            self.reviewer,
            "console",
            tenant="org",
            action_limit=2,
            action_offset=0,
        )
        self.assertEqual(
            [row["id"] for row in review["actions"]], newest_first[:2]
        )
        self.assertTrue(all(row["state"] == "pending" for row in review["actions"]))
        self.assertTrue(review["actions_truncated"])
        self.assertEqual(review["actions_next_offset"], 2)
        for bad in (0, MAX_ACTION_LIMIT + 1, -1, True, "2", 1.5):
            with self.subTest(bad_limit=bad):
                self.assertEqual(
                    self.run_op(
                        self.admin,
                        "console",
                        tenant="org",
                        action_limit=bad,
                    )["reason"],
                    "invalid_arguments",
                )
        for bad in (-1, MAX_PAGE_OFFSET + 1, True, "0", 1.5):
            with self.subTest(bad_offset=bad):
                self.assertEqual(
                    self.run_op(
                        self.admin,
                        "console",
                        tenant="org",
                        action_offset=bad,
                    )["reason"],
                    "invalid_arguments",
                )

    def test_per_task_pending_approval_limit(self):
        action_ids = self.propose_many(MAX_PENDING_ACTIONS_PER_TASK)
        denied = self.run_op(
            self.agent, "propose", task=self.task, amount=1
        )
        self.assertEqual(denied["outcome"], "denied")
        self.assertEqual(denied["reason"], "too_many_pending_actions")
        queue = self.run_op(self.reviewer, "queue", limit=MAX_QUEUE_LIMIT)
        self.assertEqual(len(queue["pending"]), MAX_PENDING_ACTIONS_PER_TASK)
        self.assertEqual(
            self.run_op(
                self.reviewer, "review", action=action_ids[0], approve=True
            )["outcome"],
            "approved",
        )
        self.assertEqual(
            self.run_op(
                self.agent, "propose", task=self.task, amount=2
            )["outcome"],
            "approval_required",
        )
        # Only active pending approvals count toward the per-task limit.
        with patch("time.time", return_value=time.time() + 400):
            self.assertEqual(
                self.run_op(
                    self.agent, "propose", task=self.task, amount=3
                )["outcome"],
                "approval_required",
            )

    def test_queue_tenant_filter_excludes_other_tenant_pending_actions(self):
        org_action = self.propose_many(1)[0]
        self.run_op(self.admin, "publish", tenant="other", enabled=True, ceiling=500)
        other_tokens = {}
        for role in ("user", "agent", "reviewer"):
            other_tokens[role] = self.run_op(
                self.admin,
                "issue",
                tenant="other",
                id=f"other-{role}",
                role=role,
                ttl=3600,
            )["token"]
        self.run_op(
            self.admin,
            "ticket",
            tenant="other",
            ticket="other-case",
            owner="other-user",
            balance=1000,
        )
        other_task = self.run_op(
            other_tokens["user"],
            "delegate",
            agent="other-agent",
            ticket="other-case",
            ceiling=500,
            ttl=900,
        )["task"]
        other_action = self.run_op(
            other_tokens["agent"],
            "propose",
            task=other_task,
            amount=123,
        )["action"]
        org_queue = self.run_op(self.reviewer, "queue", limit=1)
        self.assertEqual(
            [row["id"] for row in org_queue["pending"]],
            [org_action],
        )
        self.assertNotIn(other_action, [row["id"] for row in org_queue["pending"]])
        full_org_queue = self.run_op(self.reviewer, "queue", limit=MAX_QUEUE_LIMIT)
        org_ids = [row["id"] for row in full_org_queue["pending"]]
        self.assertIn(org_action, org_ids)
        self.assertNotIn(other_action, org_ids)
        self.assertTrue(all(row["task"] != other_task for row in full_org_queue["pending"]))
        other_queue = self.run_op(other_tokens["reviewer"], "queue", limit=1)
        self.assertEqual(
            [row["id"] for row in other_queue["pending"]],
            [other_action],
        )
        self.assertNotIn(org_action, [row["id"] for row in other_queue["pending"]])


class ActionIndexTests(unittest.TestCase):
    OLD_INDEX_DDL = (
        "CREATE INDEX IF NOT EXISTS actions_task_state_expires "
        "ON actions(task,state,expires);\n"
    )

    def _old_schema(self):
        schema = store_module.SCHEMA.replace(self.OLD_INDEX_DDL, "")
        self.assertNotIn("actions_task_state_expires", schema)
        return schema

    def test_new_database_creates_actions_index_and_query_plan_uses_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.sqlite"
            Store(path, secrets.token_urlsafe(32)).close()
            conn = sqlite3.connect(path)
            try:
                names = [row[1] for row in conn.execute("PRAGMA index_list(actions)")]
                self.assertIn("actions_task_state_expires", names)
                plan = "\n".join(
                    row[3]
                    for row in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT count(*) FROM actions "
                        "WHERE task=? AND state='pending' AND expires>?",
                        ("task-id", 0),
                    )
                )
                self.assertIn("actions_task_state_expires", plan)
                self.assertIn("SEARCH actions", plan)
            finally:
                conn.close()

    def test_existing_old_database_is_upgraded_and_reopen_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite"
            admin = secrets.token_urlsafe(32)
            now = int(time.time())
            task_id = "a" * 32
            conn = sqlite3.connect(path)
            try:
                conn.executescript(self._old_schema())
                with conn:
                    conn.execute(
                        "INSERT INTO tasks(id,tenant,owner,agent,ticket,ceiling,revision,expires,revoked) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (task_id, "org", "owner", "agent", "case", 500, 1, now + 3600, 0),
                    )
                    conn.executemany(
                        "INSERT INTO actions(id,task,amount,state,reviewer,expires) "
                        "VALUES(?,?,?,'pending',NULL,?)",
                        (
                            (f"act{index:029x}", task_id, 1, now + 300)
                            for index in range(2000)
                        ),
                    )
                names = [row[1] for row in conn.execute("PRAGMA index_list(actions)")]
                self.assertNotIn("actions_task_state_expires", names)
            finally:
                conn.close()
            Store(path, admin).close()
            conn = sqlite3.connect(path)
            try:
                names = [row[1] for row in conn.execute("PRAGMA index_list(actions)")]
                self.assertIn("actions_task_state_expires", names)
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM actions").fetchone()[0], 2000
                )
                plan = "\n".join(
                    row[3]
                    for row in conn.execute(
                        "EXPLAIN QUERY PLAN SELECT count(*) FROM actions "
                        "WHERE task=? AND state='pending' AND expires>?",
                        (task_id, now),
                    )
                )
                self.assertIn("actions_task_state_expires", plan)
            finally:
                conn.close()
            started = time.monotonic()
            Store(path, admin).close()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0)
            conn = sqlite3.connect(path)
            try:
                indexes = [
                    row[1] for row in conn.execute("PRAGMA index_list(actions)")
                ]
                self.assertEqual(
                    indexes.count("actions_task_state_expires"), 1
                )
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM actions").fetchone()[0], 2000
                )
            finally:
                conn.close()

    def test_initialization_retries_when_database_is_locked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locked.sqlite"
            admin = secrets.token_urlsafe(32)
            conn = sqlite3.connect(path)
            try:
                conn.executescript(self._old_schema())
            finally:
                conn.close()
            locked = threading.Event()
            release = threading.Event()

            def hold_lock():
                holder = sqlite3.connect(path, timeout=5, isolation_level=None)
                try:
                    holder.execute("BEGIN IMMEDIATE")
                    locked.set()
                    release.wait(6)
                    holder.execute("ROLLBACK")
                finally:
                    holder.close()

            thread = threading.Thread(target=hold_lock, daemon=True)
            thread.start()
            self.assertTrue(locked.wait(2))
            timer = threading.Timer(2.3, release.set)
            timer.start()
            try:
                started = time.monotonic()
                Store(path, admin).close()
                elapsed = time.monotonic() - started
            finally:
                release.set()
                timer.cancel()
                thread.join(timeout=5)
            self.assertGreaterEqual(elapsed, 1.5)
            self.assertLess(elapsed, 8)
            self.assertFalse(thread.is_alive())
            conn = sqlite3.connect(path)
            try:
                names = [row[1] for row in conn.execute("PRAGMA index_list(actions)")]
                self.assertIn("actions_task_state_expires", names)
            finally:
                conn.close()


class RevocationTests(TaskFixture):
    """Explicit revocation acceptance points from the local task scope.

    Behavior locked here: repeated revokes stay allowed and audited, only the
    task owner or directly issuing Agent may revoke, and revoke/execute are
    serialized by transaction order.
    """

    def new_task(self, ceiling=500, ttl=900):
        return self.run_op(
            self.user,
            "delegate",
            agent="agent",
            ticket="case",
            ceiling=ceiling,
            ttl=ttl,
        )["task"]

    def approve(self, task, amount=300):
        action = self.run_op(self.agent, "propose", task=task, amount=amount)[
            "action"
        ]
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=action, approve=True)[
                "outcome"
            ],
            "approved",
        )
        return action

    def ledger(self, query, *args):
        db = sqlite3.connect(self.path)
        try:
            return db.execute(query, args).fetchone()
        finally:
            db.close()

    def ticket_task(self, ticket):
        self.run_op(
            self.admin,
            "ticket",
            tenant="org",
            ticket=ticket,
            owner="user",
            balance=1000,
        )
        task = self.run_op(
            self.user,
            "delegate",
            agent="agent",
            ticket=ticket,
            ceiling=500,
            ttl=900,
        )["task"]
        return task, self.approve(task)

    def test_revoke_immediately_invalidates_and_blocks_approved_action(self):
        task = self.new_task()
        approved = self.approve(task)
        pending = self.run_op(self.agent, "propose", task=task, amount=100)["action"]
        sibling = self.new_task()
        self.assertEqual(
            self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
        )
        for op, kwargs in (
            ("read", {"task": task}),
            ("propose", {"task": task, "amount": 10}),
            ("execute", {"action": approved}),
            ("invoke", {"task": task, "resource": "unknown", "arguments": {}}),
        ):
            self.assertEqual(
                self.run_op(self.agent, op, **kwargs)["reason"], "inactive_task"
            )
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=pending, approve=True)[
                "reason"
            ],
            "inactive_task",
        )
        self.assertEqual(self.run_op(self.reviewer, "queue")["pending"], [])
        # A sibling task on the same ticket keeps its balance and stays usable.
        self.assertEqual(
            self.run_op(self.agent, "read", task=sibling)["balance"], 1000
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        revokes = [e for e in events if e["op"] == "revoke" and e["task"] == task]
        self.assertEqual(
            [(e["actor"], e["outcome"]) for e in revokes], [("user", "allowed")]
        )
        self.assertTrue(
            any(
                e["op"] == "execute"
                and e["action"] == approved
                and e["task"] == task
                and e["outcome"] == "inactive_task"
                for e in events
            )
        )

    def test_repeated_revoke_is_idempotent(self):
        # Repeated revoke returns allowed, each attempt is audited, and revoked
        # state plus the first revocation audit time stay intact.
        task = self.new_task()
        base = int(time.time())
        with patch("time.time", return_value=base):
            self.assertEqual(
                self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
            )
        self.assertEqual(
            self.ledger("SELECT revoked FROM tasks WHERE id=?", task), (1,)
        )
        with patch("time.time", return_value=base + 1):
            for _ in range(2):
                self.assertEqual(
                    self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
                )
        self.assertEqual(
            self.ledger("SELECT revoked FROM tasks WHERE id=?", task), (1,)
        )
        concurrent = self.new_task()
        stores = [Store(self.path, self.admin) for _ in range(2)]

        def revoke(store):
            return store.run(self.user, "revoke", task=concurrent)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(revoke, stores))
        self.assertEqual([r["outcome"] for r in results], ["allowed", "allowed"])
        reopened = Store(self.path, self.admin)
        for key in (task, concurrent):
            self.assertEqual(
                reopened.run(self.agent, "read", task=key)["reason"],
                "inactive_task",
            )
        events = reopened.run(self.admin, "audit", tenant="org", after=0)["events"]
        attempts = [e for e in events if e["op"] == "revoke" and e["task"] == task]
        self.assertEqual([e["outcome"] for e in attempts], ["allowed"] * 3)
        self.assertEqual([e["ts"] for e in attempts], [base, base + 1, base + 1])
        self.assertEqual(
            len(
                [
                    e
                    for e in events
                    if e["op"] == "revoke" and e["task"] == concurrent
                ]
            ),
            2,
        )

    def test_unauthorized_and_cross_tenant_revoke_denied(self):
        other = self.run_op(
            self.admin, "issue", tenant="org", id="other", role="user", ttl=300
        )["token"]
        foreign = self.run_op(
            self.admin, "issue", tenant="other", id="foreign", role="user", ttl=300
        )["token"]
        task = self.new_task()
        approved = self.approve(task)
        denied = [
            (rest, self.run_op(rest, "revoke", task=task)["reason"])
            for rest in (other, self.reviewer, self.agent)
        ]
        denied.append(
            (
                self.admin,
                self.run_op(self.admin, "revoke", tenant="org", task=task)["reason"],
            )
        )
        self.assertEqual(
            denied,
            [
                (other, "wrong_owner"),
                (self.reviewer, "wrong_owner"),
                (self.agent, "wrong_owner"),
                (self.admin, "wrong_owner"),
            ],
        )
        self.assertEqual(
            self.run_op(foreign, "revoke", task=task)["reason"], "unknown_task"
        )
        # Denied attempts leave the grant usable.
        self.assertEqual(
            self.run_op(self.agent, "execute", action=approved)["outcome"], "executed"
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        wrong = [
            (e["actor"], e["outcome"])
            for e in events
            if e["op"] == "revoke" and e["task"] == task
        ]
        self.assertEqual(
            wrong,
            [
                ("other", "wrong_owner"),
                ("reviewer", "wrong_owner"),
                ("agent", "wrong_owner"),
                ("admin", "wrong_owner"),
            ],
        )
        self.assertFalse(any(e["actor"] == "foreign" for e in events))
        foreign_events = self.run_op(
            self.admin, "audit", tenant="other", after=0
        )["events"]
        self.assertEqual(
            [
                (e["op"], e["outcome"])
                for e in foreign_events
                if e["actor"] == "foreign" and e["op"] == "revoke"
            ],
            [("revoke", "unknown_task")],
        )

    def test_revoke_and_execute_concurrency_is_linearizable(self):
        # Transaction order decides. Execute-then-revoke keeps the execution;
        # revoke-then-execute denies with inactive_task. Balance, action state
        # and audit order must agree in both orders and under races.
        task, action = self.ticket_task("ticket-exec-first")
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["outcome"], "executed"
        )
        self.assertEqual(
            self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
        )
        self.assertEqual(
            self.ledger(
                "SELECT balance FROM tickets WHERE tenant=? AND id=?",
                "org",
                "ticket-exec-first",
            ),
            (700,),
        )
        self.assertEqual(
            self.ledger("SELECT state FROM actions WHERE id=?", action), ("executed",)
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        revoke_event = next(
            e for e in events if e["op"] == "revoke" and e["task"] == task
        )
        execute_event = next(
            e for e in events if e["op"] == "execute" and e["action"] == action
        )
        self.assertEqual(execute_event["outcome"], "executed")
        self.assertLess(execute_event["seq"], revoke_event["seq"])
        self.assertEqual(
            self.run_op(self.agent, "read", task=task)["reason"], "inactive_task"
        )
        task, action = self.ticket_task("ticket-revoke-first")
        self.assertEqual(
            self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
        )
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            self.ledger(
                "SELECT balance FROM tickets WHERE tenant=? AND id=?",
                "org",
                "ticket-revoke-first",
            ),
            (1000,),
        )
        self.assertEqual(
            self.ledger("SELECT state FROM actions WHERE id=?", action), ("approved",)
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        revoke_event = next(
            e for e in events if e["op"] == "revoke" and e["task"] == task
        )
        denied_event = next(
            e for e in events if e["op"] == "execute" and e["action"] == action
        )
        self.assertEqual(denied_event["outcome"], "inactive_task")
        self.assertLess(revoke_event["seq"], denied_event["seq"])
        self.assertEqual(
            self.run_op(self.agent, "read", task=task)["reason"], "inactive_task"
        )
        for index in range(4):
            ticket = f"ticket-race-{index}"
            task, action = self.ticket_task(ticket)
            revoker = Store(self.path, self.admin)
            executor = Store(self.path, self.admin)
            with ThreadPoolExecutor(2) as pool:
                revoking = pool.submit(revoker.run, self.user, "revoke", task=task)
                running = pool.submit(executor.run, self.agent, "execute", action=action)
                revoked = revoking.result()
                result = running.result()
            self.assertEqual(revoked["outcome"], "allowed")
            if result["outcome"] == "executed":
                outcome, state, balance = "executed", "executed", 700
            else:
                self.assertEqual(result["reason"], "inactive_task")
                outcome, state, balance = "inactive_task", "approved", 1000
            self.assertEqual(
                self.ledger("SELECT state FROM actions WHERE id=?", action), (state,)
            )
            self.assertEqual(
                self.ledger(
                    "SELECT balance FROM tickets WHERE tenant=? AND id=?", "org", ticket
                ),
                (balance,),
            )
            events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
            revoke_event = next(
                e for e in events if e["op"] == "revoke" and e["task"] == task
            )
            execute_event = next(
                e for e in events if e["op"] == "execute" and e["action"] == action
            )
            self.assertEqual(execute_event["outcome"], outcome)
            if outcome == "executed":
                self.assertLess(execute_event["seq"], revoke_event["seq"])
            else:
                self.assertLess(revoke_event["seq"], execute_event["seq"])
            self.assertEqual(
                self.run_op(self.agent, "read", task=task)["reason"],
                "inactive_task",
            )

    def test_revocation_survives_store_reopen(self):
        task = self.new_task()
        approved = self.approve(task)
        self.assertEqual(
            self.run_op(self.user, "revoke", task=task)["outcome"], "allowed"
        )
        reopened = Store(self.path, self.admin)
        self.assertEqual(
            reopened.run(self.agent, "read", task=task)["reason"], "inactive_task"
        )
        self.assertEqual(
            reopened.run(self.agent, "execute", action=approved)["reason"],
            "inactive_task",
        )
        self.assertEqual(
            reopened.run(self.admin, "audit", tenant="org", after=0)["events"][-1][
                "outcome"
            ],
            "inactive_task",
        )
        events = reopened.run(self.admin, "audit", tenant="org", after=0)["events"]
        revokes = [e for e in events if e["op"] == "revoke" and e["task"] == task]
        self.assertEqual(
            [(e["actor"], e["outcome"]) for e in revokes], [("user", "allowed")]
        )


class ExpiryWaitTests(TaskFixture):
    def hold_write(self, release):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            release.wait(5)
            db.execute("ROLLBACK")
        finally:
            db.close()

    def run_across_lock_wait(self, operation, clock, starting_now, expired_now):
        entered = threading.Event()
        release = threading.Event()
        original = Store._connect_write

        def wrapped(store, *args, **kwargs):
            entered.set()
            return original(store, *args, **kwargs)

        holder = threading.Thread(
            target=self.hold_write, args=(release,), daemon=True
        )
        holder.start()
        time.sleep(0.1)
        box = {}
        clock[0] = starting_now

        def run():
            try:
                box["result"] = operation()
            except Exception as error:
                box["error"] = error

        with patch.object(Store, "_connect_write", wrapped):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(2))
            clock[0] = expired_now
            release.set()
            worker.join(timeout=5)
        holder.join(timeout=5)
        return box

    def principal_expiry(self, uid, tenant="org"):
        db = sqlite3.connect(self.path)
        try:
            return db.execute(
                "SELECT expires FROM principals WHERE tenant=? AND id=?",
                (tenant, uid),
            ).fetchone()[0]
        finally:
            db.close()

    def action_expiry(self, action):
        db = sqlite3.connect(self.path)
        try:
            return db.execute(
                "SELECT expires FROM actions WHERE id=?", (action,)
            ).fetchone()[0]
        finally:
            db.close()

    def test_credential_expiry_during_lock_wait_is_denied(self):
        token = self.run_op(
            self.admin, "rotate", tenant="org", id="user", ttl=60
        )["token"]
        self.user = token
        expires = self.principal_expiry("user")
        clock = [expires - 1]
        with patch("time.time", side_effect=lambda: clock[0]):
            box = self.run_across_lock_wait(
                lambda: self.run_op(token, "revoke", task=self.task),
                clock,
                expires - 1,
                expires,
            )
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["result"]["reason"], "unauthenticated")
        # The unexpired path is unaffected once the clock is back to normal.
        self.assertEqual(
            self.run_op(self.user, "revoke", task=self.task)["outcome"], "allowed"
        )

    def test_approval_expiry_during_lock_wait_is_denied(self):
        action = self.approve()
        expires = self.action_expiry(action)
        clock = [expires - 1]
        with patch("time.time", side_effect=lambda: clock[0]):
            box = self.run_across_lock_wait(
                lambda: self.run_op(self.agent, "execute", action=action),
                clock,
                expires - 1,
                expires,
            )
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["result"]["reason"], "approval_inactive")
        with patch("time.time", side_effect=lambda: clock[0]):
            self.assertEqual(
                self.run_op(self.agent, "execute", action=action)["reason"],
                "approval_inactive",
            )
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.task)["balance"], 1000
        )
        # A fresh, unexpired approval still executes normally.
        fresh = self.approve()
        fresh_expires = self.action_expiry(fresh)
        clock[0] = fresh_expires - 1
        with patch("time.time", side_effect=lambda: clock[0]):
            self.assertEqual(
                self.run_op(self.agent, "execute", action=fresh)["outcome"],
                "executed",
            )


class SlowRegistry:
    def __init__(self, delay=0.2, fingerprint="fingerprint-1"):
        self.delay = delay
        self.fingerprint = fingerprint
        self.fail = False
        self.gate = None
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.lock = threading.Lock()

    def lookup(self, agent, alias):
        with self.lock:
            self.active += 1
            self.calls += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.gate is not None:
                if not self.gate.wait(3):
                    raise RegistryUnavailable
            elif self.delay:
                time.sleep(self.delay)
            if self.fail:
                raise RegistryUnavailable
            return self.fingerprint
        finally:
            with self.lock:
                self.active -= 1

    def evidence(self, ids):
        return {}


class RegistryFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.sqlite"
        self.admin = secrets.token_urlsafe(32)
        self.registry = SlowRegistry()
        self.db = Store(self.path, self.admin, self.registry)
        self.run_op = self.db.run
        self.run_op(self.admin, "publish", tenant="org", enabled=True, ceiling=500)
        for role in ("user", "reviewer"):
            token = self.run_op(
                self.admin, "issue", id=role, tenant="org", role=role, ttl=3600
            )["token"]
            setattr(self, role, token)
        self.agent = self.run_op(
            self.admin,
            "issue",
            id="agent",
            tenant="org",
            role="agent",
            key_alias="support",
            ttl=3600,
        )["token"]
        self.run_op(
            self.admin,
            "ticket",
            tenant="org",
            ticket="case",
            owner="user",
            balance=1000,
        )
        self.rule = {
            "name": "clock",
            "owner": "user",
            "agent": "agent",
            "server_id": "clock",
            "tool": "utc_time",
            "arguments": {},
        }
        self.run_op(
            self.admin,
            "publish",
            tenant="org",
            enabled=True,
            ceiling=500,
            resources=[self.rule],
        )
        self.task = self.delegate()

    def delegate(self, **kwargs):
        args = {
            "ticket": "case",
            "agent": "agent",
            "ceiling": 500,
            "ttl": 900,
        }
        args.update(kwargs)
        return self.run_op(self.user, "delegate", **args)["task"]

    def audit(self, tenant="org"):
        return self.run_op(self.admin, "audit", tenant=tenant, after=0)["events"]


class SlowRegistryTests(RegistryFixture):
    def test_revoke_under_slow_registry_is_fast_and_blocks_allows(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=100)[
            "action"
        ]
        self.run_op(self.reviewer, "review", action=action, approve=True)
        pending = self.run_op(self.agent, "propose", task=self.task, amount=50)[
            "action"
        ]
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                self.db.run(self.agent, "read", task=self.task)

        threads = [threading.Thread(target=loop, daemon=True) for _ in range(20)]
        for thread in threads:
            thread.start()
        try:
            time.sleep(0.3)
            started = time.monotonic()
            result = self.db.run(self.user, "revoke", task=self.task)
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)
        self.assertEqual(result["outcome"], "allowed")
        self.assertLess(elapsed, 3.0)
        for op, kwargs in (
            ("read", {"task": self.task}),
            ("propose", {"task": self.task, "amount": 10}),
            ("execute", {"action": action}),
            ("invoke", {"task": self.task, "resource": "clock", "arguments": {}}),
            (
                "subdelegate",
                {"task": self.task, "agent": "agent", "ceiling": 0, "ttl": 60},
            ),
        ):
            self.assertEqual(
                self.run_op(self.agent, op, **kwargs)["reason"], "inactive_task"
            )
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=pending, approve=True)[
                "reason"
            ],
            "inactive_task",
        )
        events = self.audit()
        revoke_seq = next(
            event["seq"]
            for event in events
            if event["op"] == "revoke"
            and event["actor"] == "user"
            and event["task"] == self.task
            and event["outcome"] == "allowed"
        )
        allowed_outcomes = {"allowed", "executed", "approval_required"}
        later_allows = [
            event
            for event in events
            if event["seq"] > revoke_seq
            and event["op"] in ("read", "propose", "execute", "review", "invoke")
            and event["outcome"] in allowed_outcomes
        ]
        self.assertEqual(later_allows, [])
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.task)["reason"], "inactive_task"
        )

    def test_disable_under_slow_registry_is_fast_and_timeline_records_it(self):
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                self.db.run(
                    self.agent,
                    "invoke",
                    task=self.task,
                    resource="clock",
                    arguments={},
                )

        threads = [threading.Thread(target=loop, daemon=True) for _ in range(20)]
        for thread in threads:
            thread.start()
        try:
            time.sleep(0.3)
            started = time.monotonic()
            result = self.db.run(self.admin, "disable", tenant="org", id="agent")
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)
        self.assertEqual(result["outcome"], "allowed")
        self.assertLess(elapsed, 3.0)
        self.assertEqual(
            self.run_op(
                self.agent,
                "invoke",
                task=self.task,
                resource="clock",
                arguments={},
            )["reason"],
            "unauthenticated",
        )
        events = self.audit()
        disable_seq = next(
            event["seq"]
            for event in events
            if event["op"] == "disable"
            and event["actor"] == "admin"
            and event["outcome"] == "allowed"
        )
        later_allows = [
            event
            for event in events
            if event["seq"] > disable_seq
            and event["op"] in ("read", "propose", "execute", "review", "invoke")
            and event["outcome"] in {"allowed", "executed", "approval_required"}
        ]
        self.assertEqual(later_allows, [])
        timeline_result = timeline(self.db, self.admin, "org", self.task)
        self.assertEqual(timeline_result["outcome"], "allowed")
        self.assertTrue(
            any(
                event["op"] == "disable"
                and event["task"] == self.task
                and event["outcome"] == "revoked"
                for event in timeline_result["events"]
            )
        )

    def test_registry_outage_fails_closed(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=100)[
            "action"
        ]
        self.run_op(self.reviewer, "review", action=action, approve=True)
        self.registry.fail = True
        for op, kwargs in (
            ("read", {"task": self.task}),
            ("propose", {"task": self.task, "amount": 10}),
            ("execute", {"action": action}),
            ("invoke", {"task": self.task, "resource": "clock", "arguments": {}}),
        ):
            self.assertEqual(
                self.run_op(self.agent, op, **kwargs)["reason"],
                "registry_unavailable",
            )
        self.assertEqual(
            self.run_op(
                self.user,
                "delegate",
                ticket="case",
                agent="agent",
                ceiling=0,
                ttl=60,
            )["reason"],
            "registry_unavailable",
        )
        self.assertEqual(
            self.run_op(self.user, "revoke", task=self.task)["outcome"], "allowed"
        )
        self.assertEqual(
            self.run_op(self.admin, "disable", tenant="org", id="agent")["outcome"],
            "allowed",
        )

    def test_per_agent_concurrency_limit(self):
        self.db.max_agent_concurrency = 2
        self.registry.gate = threading.Event()
        results = []
        lock = threading.Lock()

        def call():
            outcome = self.db.run(self.agent, "read", task=self.task)
            with lock:
                results.append(outcome)

        threads = [threading.Thread(target=call) for _ in range(6)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with lock:
                busy = sum(1 for r in results if r.get("reason") == "agent_busy")
            if self.registry.active == 2 and busy == 4:
                break
            time.sleep(0.01)
        self.assertEqual(self.registry.active, 2)
        self.assertEqual(
            sum(1 for r in results if r.get("reason") == "agent_busy"), 4
        )
        self.registry.gate.set()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(self.registry.max_active, 2)
        self.assertEqual(sum(1 for r in results if r["outcome"] == "allowed"), 2)
        self.assertEqual(
            sum(1 for r in results if r.get("reason") == "agent_busy"), 4
        )

    def test_revoke_and_disable_retry_when_sqlite_is_locked(self):
        holder = threading.Thread(target=self._hold_lock, args=(0.45,))
        holder.start()
        time.sleep(0.1)
        started = time.monotonic()
        revoked = self.db.run(self.user, "revoke", task=self.task)
        elapsed = time.monotonic() - started
        holder.join(timeout=5)
        self.assertEqual(revoked["outcome"], "allowed")
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 3.0)
        second = self.delegate()
        holder = threading.Thread(target=self._hold_lock, args=(0.45,))
        holder.start()
        time.sleep(0.1)
        disabled = self.db.run(self.admin, "disable", tenant="org", id="agent")
        holder.join(timeout=5)
        self.assertEqual(disabled["outcome"], "allowed")
        self.assertEqual(
            self.db.run(self.agent, "read", task=second)["reason"], "unauthenticated"
        )

    def _hold_lock(self, seconds):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            time.sleep(seconds)
            db.execute("COMMIT")
        finally:
            db.close()

    def _slot_counts(self):
        root = os.path.realpath(self.path)
        with _AGENT_SLOTS.lock:
            return {key: value for key, value in _AGENT_SLOTS.counts.items() if key[0] == root}

    def test_revoke_uses_separate_slots_when_normal_slots_are_full(self):
        self.registry.delay = 0
        self.registry.gate = threading.Event()
        results = []
        lock = threading.Lock()

        def delegating_loop():
            outcome = self.db.run(
                self.user,
                "delegate",
                ticket="case",
                agent="agent",
                ceiling=500,
                ttl=600,
            )
            with lock:
                results.append(outcome)

        user_threads = [
            threading.Thread(target=delegating_loop, daemon=True) for _ in range(6)
        ]
        for thread in user_threads:
            thread.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with lock:
                busy = sum(1 for r in results if r.get("reason") == "agent_busy")
            if self.registry.active == 4 and busy == 2:
                break
            time.sleep(0.01)
        self.assertEqual(self.registry.active, 4)
        self.assertEqual(
            sum(1 for r in results if r.get("reason") == "agent_busy"), 2
        )
        revoked = self.db.run(self.user, "revoke", task=self.task)
        self.assertEqual(revoked["outcome"], "allowed")
        self.registry.gate.set()
        for thread in user_threads:
            thread.join(timeout=5)
        self.assertEqual(
            sum(1 for r in results if r["outcome"] == "allowed"), 4
        )
        self.assertEqual(self._slot_counts(), {})

        # An Agent revoking its own child task is also independent of its normal slots.
        self.run_op(
            self.admin, "issue", tenant="org", id="a2", role="agent", key_alias="a2", ttl=3600
        )
        self.run_op(
            self.admin,
            "publish",
            tenant="org",
            enabled=True,
            ceiling=500,
            delegates=["a2"],
        )
        root = self.run_op(
            self.user,
            "delegate",
            ticket="case",
            agent="agent",
            ceiling=500,
            ttl=600,
            delegates=["a2"],
        )["task"]
        child = self.run_op(
            self.agent,
            "subdelegate",
            task=root,
            agent="a2",
            ceiling=300,
            ttl=300,
        )["task"]
        self.registry.gate = threading.Event()
        agent_results = []

        def agent_read():
            outcome = self.db.run(self.agent, "read", task=root)
            with lock:
                agent_results.append(outcome)

        agent_threads = [threading.Thread(target=agent_read, daemon=True) for _ in range(6)]
        for thread in agent_threads:
            thread.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with lock:
                busy = sum(1 for r in agent_results if r.get("reason") == "agent_busy")
            if self.registry.active == 4 and busy == 2:
                break
            time.sleep(0.01)
        self.assertEqual(self.registry.active, 4)
        self.assertEqual(
            self.db.run(self.agent, "revoke", task=child)["outcome"], "allowed"
        )
        self.registry.gate.set()
        for thread in agent_threads:
            thread.join(timeout=5)
        self.assertEqual(self._slot_counts(), {})

    def test_revoke_slots_are_bounded_and_do_not_consume_normal_slots(self):
        self.db.max_revoke_concurrency = 1
        self.registry.delay = 0
        held = threading.Event()
        release = threading.Event()
        holder = threading.Thread(
            target=self._hold_write_lock, args=(held, release), daemon=True
        )
        holder.start()
        self.assertTrue(held.wait(2))
        box = {}

        def revoke():
            box["result"] = self.db.run(self.user, "revoke", task=self.task)

        first = threading.Thread(target=revoke, daemon=True)
        first.start()
        root = os.path.realpath(self.path)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            counts = self._slot_counts()
            if counts.get((root, "revoke", "org", "user")) == 1:
                break
            time.sleep(0.01)
        self.assertEqual(self._slot_counts(), {(root, "revoke", "org", "user"): 1})
        self.assertEqual(
            self.db.run(self.user, "revoke", task=self.task)["reason"], "agent_busy"
        )
        self.assertEqual(
            self.db.run(self.user, "console", tenant="org")["outcome"], "allowed"
        )
        self.assertEqual(
            self._slot_counts(), {(root, "revoke", "org", "user"): 1}
        )
        release.set()
        first.join(timeout=5)
        holder.join(timeout=5)
        self.assertEqual(box["result"]["outcome"], "allowed")
        self.assertEqual(self._slot_counts(), {})
        self.assertEqual(
            self.db.run(self.user, "revoke", task=self.task)["outcome"], "allowed"
        )
        self.assertEqual(self._slot_counts(), {})

    def _hold_write_lock(self, held, release):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            held.set()
            release.wait(5)
            db.execute("ROLLBACK")
        finally:
            db.close()

    def _blocked_agent_execute(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=100)[
            "action"
        ]
        self.run_op(self.reviewer, "review", action=action, approve=True)
        self.registry.delay = 0
        gate = threading.Event()
        self.registry.gate = gate
        box = {}

        def execute():
            try:
                box["result"] = self.db.run(self.agent, "execute", action=action)
            except Exception as error:
                box["error"] = error

        worker = threading.Thread(target=execute, daemon=True)
        worker.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.registry.active >= 1:
                break
            time.sleep(0.01)
        self.assertEqual(self.registry.active, 1)
        return action, gate, worker, box

    def _finish_blocked_execute(self, gate, worker, box):
        gate.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", box, box.get("error"))
        return box["result"]

    def _fast_admin_store(self, fingerprint="fingerprint-1"):
        registry = Mock()
        registry.lookup.return_value = fingerprint
        registry.evidence.return_value = {}
        return Store(self.path, self.admin, registry)

    def test_rotation_during_preflight_window_is_rejected(self):
        _, gate, worker, box = self._blocked_agent_execute()
        admin_store = self._fast_admin_store()
        rotated = admin_store.run(
            self.admin, "rotate", tenant="org", id="agent", ttl=3600
        )
        self.assertEqual(rotated["outcome"], "allowed")
        result = self._finish_blocked_execute(gate, worker, box)
        self.assertEqual(result["outcome"], "denied")
        self.assertEqual(result["reason"], "unauthenticated")
        self.assertEqual(
            self.db.run(self.agent, "execute", action=None)["reason"],
            "unauthenticated",
        )
        self.assertEqual(
            admin_store.run(rotated["token"], "read", task=self.task)["outcome"],
            "allowed",
        )

    def test_rotation_during_lock_wait_is_rejected(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=100)[
            "action"
        ]
        self.run_op(self.reviewer, "review", action=action, approve=True)
        self.registry.delay = 0
        self.registry.gate = None
        updated = threading.Event()
        release = threading.Event()
        entered = threading.Event()
        original = Store._connect_write

        def wrapped(store, *args, **kwargs):
            entered.set()
            return original(store, *args, **kwargs)

        def hold_rotation():
            holder = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                holder.execute(
                    "UPDATE principals SET token=? WHERE tenant=? AND id=?",
                    ("f" * 64, "org", "agent"),
                )
                updated.set()
                release.wait(5)
                holder.execute("COMMIT")
            finally:
                holder.close()

        holder_thread = threading.Thread(target=hold_rotation, daemon=True)
        holder_thread.start()
        self.assertTrue(updated.wait(2))
        box = {}

        def execute():
            try:
                box["result"] = self.db.run(self.agent, "execute", action=action)
            except Exception as error:
                box["error"] = error

        with patch.object(Store, "_connect_write", wrapped):
            worker = threading.Thread(target=execute, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(2))
            release.set()
            worker.join(timeout=5)
        holder_thread.join(timeout=5)
        self.assertNotIn("error", box, box.get("error"))
        self.assertEqual(box["result"]["outcome"], "denied")
        self.assertEqual(box["result"]["reason"], "unauthenticated")
        self.assertEqual(
            self.db.run(self.agent, "execute", action=action)["reason"],
            "unauthenticated",
        )

    def test_disable_during_preflight_window_is_rejected(self):
        action, gate, worker, box = self._blocked_agent_execute()
        disabled = self.db.run(self.admin, "disable", tenant="org", id="agent")
        self.assertEqual(disabled["outcome"], "allowed")
        result = self._finish_blocked_execute(gate, worker, box)
        self.assertEqual(result["outcome"], "denied")
        self.assertIn(result["reason"], ("unauthenticated", "inactive_identity"))
        self.assertIn(
            self.db.run(self.agent, "execute", action=action)["outcome"], ("denied",)
        )

    def test_revoke_during_preflight_window_is_rejected(self):
        action, gate, worker, box = self._blocked_agent_execute()
        revoked = self.db.run(self.user, "revoke", task=self.task)
        self.assertEqual(revoked["outcome"], "allowed")
        result = self._finish_blocked_execute(gate, worker, box)
        self.assertEqual(result["outcome"], "denied")
        self.assertEqual(result["reason"], "inactive_task")
        self.assertEqual(
            self.db.run(self.agent, "execute", action=action)["reason"],
            "inactive_task",
        )

    def test_rebind_during_preflight_window_is_rejected(self):
        action, gate, worker, box = self._blocked_agent_execute()
        admin_store = self._fast_admin_store(fingerprint="fingerprint-2")
        rebound = admin_store.run(
            self.admin, "rebind", tenant="org", id="agent", key_alias="support", ttl=3600
        )
        self.assertEqual(rebound["outcome"], "allowed")
        result = self._finish_blocked_execute(gate, worker, box)
        self.assertEqual(result["outcome"], "denied")
        self.assertIn(
            result["reason"],
            ("unauthenticated", "inactive_task", "binding_changed"),
        )
        self.assertEqual(
            self.db.run(self.agent, "execute", action=action)["reason"],
            "unauthenticated",
        )

    def test_revoke_failure_is_audited(self):
        original = Store._run_write

        def fail(store, *args, **kwargs):
            raise RuntimeError("synthetic failure")

        with patch.object(Store, "_run_write", fail):
            with self.assertRaises(RuntimeError):
                self.db.run(self.user, "revoke", task=self.task)
        self.assertIsNotNone(original)
        events = self.audit()
        self.assertTrue(
            any(
                event["op"] == "revoke"
                and event["actor"] == "user"
                and event["task"] == self.task
                and event["outcome"] == "internal_error"
                for event in events
            )
        )


class AuditAttributionTests(TaskFixture):
    def test_admin_denied_operations_attribute_target_tenant_and_task(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=100)[
            "action"
        ]
        root = self.task
        denied = [
            ("revoke", {"task": self.task}),
            ("review", {"action": action, "approve": True}),
            ("subdelegate", {"task": root, "agent": "agent", "ceiling": 100}),
            ("queue", {}),
            ("delegate", {"ticket": "case", "agent": "agent"}),
            ("authenticate", {}),
        ]
        for op, kwargs in denied:
            result = self.run_op(self.admin, op, **kwargs)
            self.assertEqual(result["outcome"], "denied")
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        by_op = {}
        for event in events:
            if event["actor"] == "admin":
                by_op.setdefault(event["op"], []).append(event)
        self.assertTrue(
            any(
                e["outcome"] == "wrong_owner" and e["task"] == self.task
                for e in by_op.get("revoke", [])
            )
        )
        self.assertTrue(
            any(
                e["outcome"] == "wrong_role"
                and e["task"] == self.task
                and e["action"] == action
                for e in by_op.get("review", [])
            )
        )
        self.assertTrue(
            any(
                e["outcome"] == "wrong_role" and e["task"] == self.task
                for e in by_op.get("subdelegate", [])
            )
        )
        self.assertTrue(
            any(e["outcome"] == "wrong_role" for e in by_op.get("queue", []))
        )
        self.assertTrue(
            any(e["outcome"] == "wrong_role" for e in by_op.get("delegate", []))
        )
        self.assertTrue(
            any(e["outcome"] == "wrong_role" for e in by_op.get("authenticate", []))
        )
        self.assertTrue(all(e["tenant"] == "org" for e in events))

    def test_unknown_task_records_requested_id_without_cross_tenant_leak(self):
        unknown = "f" * 32
        org_events = self.run_op(self.admin, "audit", tenant="org", after=0)[
            "events"
        ]
        foreign_admin = self.run_op(
            self.admin, "issue", tenant="other", id="foreign-user", role="user", ttl=300
        )["token"]
        existing = self.run_op(foreign_admin, "revoke", task=self.task)
        missing = self.run_op(foreign_admin, "revoke", task=unknown)
        self.assertEqual(existing["reason"], "unknown_task")
        self.assertEqual(missing["reason"], "unknown_task")
        for task_id in (self.task, unknown):
            foreign_events = self.run_op(
                self.admin, "audit", tenant="other", after=0
            )["events"]
            self.assertTrue(
                any(
                    e["op"] == "revoke"
                    and e["actor"] == "foreign-user"
                    and e["outcome"] == "unknown_task"
                    and e["task"] == task_id
                    for e in foreign_events
                )
            )
        self.assertEqual(
            self.run_op(self.admin, "audit", tenant="org", after=0)["events"],
            org_events,
        )
        # Admin probing with no tenant still records the requested task ID
        # while attributing existing tasks to their real tenant.
        admin_existing = self.run_op(self.admin, "revoke", task=self.task)
        self.assertEqual(admin_existing["reason"], "wrong_owner")
        admin_missing = self.run_op(self.admin, "revoke", task=unknown)
        self.assertEqual(admin_missing["reason"], "unknown_task")
        org_events = self.run_op(self.admin, "audit", tenant="org", after=0)[
            "events"
        ]
        self.assertTrue(
            any(
                e["op"] == "revoke"
                and e["actor"] == "admin"
                and e["task"] == unknown
                and e["outcome"] == "unknown_task"
                for e in org_events
            )
        )
        self.assertTrue(
            any(
                e["op"] == "revoke"
                and e["actor"] == "admin"
                and e["task"] == self.task
                and e["outcome"] == "wrong_owner"
                for e in org_events
            )
        )

    def test_timeline_and_console_unauthorized_denials_are_audited(self):
        before = len(self.run_op(self.admin, "audit", tenant="org", after=0)["events"])
        self.assertEqual(
            timeline(self.db, self.agent, "org", self.task)["reason"], "wrong_role"
        )
        events = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertEqual(len(events), before + 1)
        self.assertEqual(
            (events[-1]["op"], events[-1]["actor"], events[-1]["task"], events[-1]["outcome"]),
            ("timeline", "agent", self.task, "wrong_role"),
        )
        self.assertEqual(
            timeline(self.db, self.admin, "other", self.task)["reason"], "unknown_task"
        )
        other = self.run_op(self.admin, "audit", tenant="other", after=0)["events"]
        self.assertTrue(
            any(
                e["op"] == "timeline"
                and e["actor"] == "admin"
                and e["task"] == self.task
                and e["outcome"] == "unknown_task"
                for e in other
            )
        )
        other_before_console = self.run_op(
            self.admin, "audit", tenant="other", after=0
        )["events"]
        org_before_console = self.run_op(
            self.admin, "audit", tenant="org", after=0
        )["events"]
        denied = self.run_op(self.user, "console", tenant="other")
        self.assertEqual(denied["reason"], "wrong_scope")
        self.assertEqual(
            self.run_op(self.admin, "audit", tenant="other", after=0)["events"],
            other_before_console,
        )
        org_console = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        self.assertEqual(len(org_console), len(org_before_console) + 1)
        self.assertEqual(
            (
                org_console[-1]["op"],
                org_console[-1]["actor"],
                org_console[-1]["outcome"],
            ),
            ("console", "user", "wrong_scope"),
        )
        allowed_before = self.run_op(
            self.admin, "audit", tenant="org", after=0
        )["events"]
        self.run_op(self.user, "console", tenant="org")
        self.assertEqual(
            self.run_op(self.admin, "audit", tenant="org", after=0)["events"],
            allowed_before,
        )

    def test_non_admin_denials_stay_in_authenticated_tenant(self):
        foreign = self.run_op(
            self.admin, "issue", tenant="other", id="foreign", role="user", ttl=300
        )["token"]
        org_before = self.run_op(self.admin, "audit", tenant="org", after=0)["events"]
        other_before = self.run_op(self.admin, "audit", tenant="other", after=0)[
            "events"
        ]
        bogus = "no-such-tenant"
        self.assertEqual(
            timeline(self.db, foreign, "org", self.task)["reason"], "wrong_role"
        )
        self.assertEqual(
            timeline(self.db, foreign, bogus, self.task)["reason"], "wrong_role"
        )
        self.assertEqual(
            self.run_op(foreign, "console", tenant="org")["reason"], "wrong_scope"
        )
        self.assertEqual(
            self.run_op(foreign, "console", tenant=bogus)["reason"], "wrong_scope"
        )
        self.assertEqual(
            self.run_op(self.admin, "audit", tenant="org", after=0)["events"],
            org_before,
        )
        self.assertEqual(
            self.run_op(self.admin, "audit", tenant=bogus, after=0)["events"], []
        )
        other_after = self.run_op(self.admin, "audit", tenant="other", after=0)[
            "events"
        ]
        last_seq = max([e["seq"] for e in other_before] or [0])
        added = [e for e in other_after if e["seq"] > last_seq]
        self.assertEqual(
            sorted((e["op"], e["actor"], e["outcome"]) for e in added),
            sorted(
                [
                    ("timeline", "foreign", "wrong_role"),
                    ("timeline", "foreign", "wrong_role"),
                    ("console", "foreign", "wrong_scope"),
                    ("console", "foreign", "wrong_scope"),
                ]
            ),
        )
        self.assertTrue(
            all(
                e["task"] == self.task
                for e in added
                if e["op"] == "timeline"
            )
        )
        db = sqlite3.connect(self.path)
        try:
            count = db.execute(
                "SELECT count(*) FROM events WHERE tenant=?", (bogus,)
            ).fetchone()[0]
        finally:
            db.close()
        self.assertEqual(count, 0)

    def test_rebind_invalidation_appears_in_timeline(self):
        from unittest.mock import Mock

        db = Store(self.path, self.admin, Mock())
        db.registry.lookup.return_value = "key1"
        agent = db.run(
            self.admin,
            "rebind",
            tenant="org",
            id="agent",
            key_alias="support",
            ttl=300,
        )["token"]
        task = db.run(
            self.user,
            "delegate",
            agent="agent",
            ticket="case",
            ceiling=500,
            ttl=200,
        )["task"]
        db.run(self.admin, "rebind", tenant="org", id="agent", key_alias="support", ttl=300)
        result = timeline(db, self.admin, "org", task)
        self.assertEqual(result["outcome"], "allowed")
        self.assertTrue(
            any(
                event["op"] == "rebind"
                and event["task"] == task
                and event["outcome"] == "revoked"
                for event in result["events"]
            )
        )
        self.assertEqual(db.run(agent, "read", task=task)["outcome"], "denied")


class RequestLimitTests(unittest.TestCase):
    def run_asgi(self, app, messages, headers=(), path="/v1/console", method="POST"):
        sent = []

        async def receive():
            if messages:
                return messages.pop(0)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": list(headers),
        }
        asyncio.run(app(scope, receive, send))
        return sent

    def test_deeply_nested_json_is_a_client_error(self):
        deep = "[" * 50000 + "]" * 50000
        with self.assertRaises(InvalidJSON):
            parse_json(deep)
        with self.assertRaises(InvalidJSON):
            parse_json("{")
        self.assertEqual(parse_json(b'{"a": [1, 2]}'), {"a": [1, 2]})

    def test_body_limit_rejects_oversize_and_preserves_normal_requests(self):
        seen = []

        async def app(scope, receive, send):
            chunks = []
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    break
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            seen.append(b"".join(chunks))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = BodyLimitMiddleware(app, max_body_bytes=64)
        normal = [{"type": "http.request", "body": b'{"a":1}', "more_body": False}]
        sent = self.run_asgi(middleware, normal, [(b"content-length", b"7")])
        self.assertEqual(sent[0]["status"], 200)
        self.assertEqual(seen[-1], b'{"a":1}')
        too_large = [{"type": "http.request", "body": b"x" * 70, "more_body": False}]
        sent = self.run_asgi(middleware, too_large, [(b"content-length", b"70")])
        self.assertEqual(sent[0]["status"], 413)
        self.assertEqual(len(seen), 1)
        chunked = [
            {"type": "http.request", "body": b"x" * 40, "more_body": True},
            {"type": "http.request", "body": b"x" * 40, "more_body": False},
        ]
        sent = self.run_asgi(middleware, chunked, [])
        self.assertEqual(sent[0]["status"], 413)
        self.assertEqual(len(seen), 1)
        self.assertEqual(MAX_API_BODY_BYTES, 64 * 1024)
        self.assertEqual(MAX_MCP_BODY_BYTES, 1024 * 1024)
        self.assertEqual(MAX_BODY_BYTES, MAX_API_BODY_BYTES)
        # A 200-level nested body is under the API byte cap and still 400.
        deep_small = ("[" * 200 + "]" * 200).encode()
        sent = self.run_asgi(
            BodyLimitMiddleware(app),
            [{"type": "http.request", "body": deep_small, "more_body": False}],
            [],
        )
        self.assertEqual(sent[0]["status"], 400)
        self.assertEqual(len(seen), 1)
        deep_body = ("[" * 50000 + "]" * 50000).encode()
        deep_messages = [
            {"type": "http.request", "body": deep_body, "more_body": False}
        ]
        sent = self.run_asgi(
            BodyLimitMiddleware(app), deep_messages, [], path="/mcp"
        )
        self.assertEqual(sent[0]["status"], 400)
        self.assertEqual(len(seen), 1)
        # /mcp gets the larger cap while ordinary endpoints keep the small cap.
        mixed = BodyLimitMiddleware(app, max_body_bytes=32, max_mcp_body_bytes=100)
        valid_mcp = b'{"pad":"' + b"x" * 60 + b'"}'
        self.assertEqual(len(valid_mcp), 70)
        sent = self.run_asgi(
            mixed,
            [{"type": "http.request", "body": valid_mcp, "more_body": False}],
            [],
            path="/mcp",
        )
        self.assertEqual(sent[0]["status"], 200)
        sent = self.run_asgi(
            mixed,
            [{"type": "http.request", "body": b"x" * 101, "more_body": False}],
            [],
            path="/mcp",
        )
        self.assertEqual(sent[0]["status"], 413)
        sent = self.run_asgi(
            mixed,
            [{"type": "http.request", "body": b"x" * 33, "more_body": False}],
            [],
            path="/v1/console",
        )
        self.assertEqual(sent[0]["status"], 413)


    def test_slow_bodies_are_bounded_in_time_and_number_per_credential(self):
        async def app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = BodyLimitMiddleware(app, read_seconds=0.3, max_reads=2)

        async def request(credential, path="/mcp", slow=True):
            sent = []

            async def receive():
                if slow:
                    await asyncio.sleep(0.05)
                return {"type": "http.request", "body": b"{}" if not slow else b" ", "more_body": slow}

            async def send(message):
                sent.append(message)

            scope = {
                "type": "http",
                "method": "PUT",
                "path": path,
                "headers": [(b"authorization", credential)],
            }
            await middleware(scope, receive, send)
            return sent[0]["status"], dict(sent[0]["headers"]).get(b"connection")

        async def scenario():
            slow = [asyncio.create_task(request(b"a")) for _ in range(3)]
            await asyncio.sleep(0.1)
            # Others, and this credential's own revoke, are not affected.
            self.assertEqual((await request(b"b", slow=False))[0], 200)
            self.assertEqual((await request(b"a", "/v1/revoke", False))[0], 200)
            self.assertEqual((await request(b"a", slow=False)), (429, b"close"))
            self.assertEqual(
                sorted([await task for task in slow]),
                [(408, b"close"), (408, b"close"), (429, b"close")],
            )
            self.assertEqual((await request(b"a", slow=False))[0], 200)

        asyncio.run(scenario())
        self.assertFalse(middleware.reads)


class ServerRequestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        loader = load_server_module(tmp.name)
        self.server = loader.__enter__()
        self.addCleanup(loader.__exit__, None, None, None)
        self.admin = self.server.admin
        self.user = self.server.store.run(
            self.admin, "issue", tenant="org", id="user", role="user", ttl=3600
        )["token"]
        self.agent = self.server.store.run(
            self.admin, "issue", tenant="org", id="agent", role="agent", ttl=3600
        )["token"]

    @staticmethod
    def headers(token, content_type="application/json"):
        return [
            ("Authorization", "Bearer " + token),
            ("Content-Type", content_type),
        ]

    def test_unauthenticated_large_and_deep_requests_are_rejected_before_body_read(self):
        receive_calls = []

        async def blocking_receive():
            receive_calls.append(1)
            await asyncio.Event().wait()

        scan = Mock(side_effect=AssertionError("body must not be scanned"))
        with patch.object(http_limits_module, "check_json_depth", scan):
            for path in ("/v1/revoke", "/v1/console", "/mcp"):
                for token in (None, "invalid-token"):
                    with self.subTest(path=path, token=token):
                        headers = [("Content-Length", str(1024 * 1024))]
                        if token is not None:
                            headers.append(("Authorization", "Bearer " + token))
                        started = time.monotonic()
                        status, _, _ = call_app(
                            self.server.app,
                            "POST",
                            path,
                            headers=headers,
                            receive=blocking_receive,
                            timeout=1,
                        )
                        elapsed = time.monotonic() - started
                        self.assertEqual(status, 401 if token is None else 403)
                        self.assertLess(elapsed, 0.5)
                        self.assertEqual(receive_calls, [])
                        scan.assert_not_called()
            # Authenticated requests over the limit are rejected from headers too.
            status, _, _ = call_app(
                self.server.app,
                "POST",
                "/v1/console",
                headers=self.headers(self.user)
                + [("Content-Length", str(MAX_API_BODY_BYTES + 1))],
                receive=blocking_receive,
                timeout=1,
            )
            self.assertEqual(status, 413)
            self.assertEqual(receive_calls, [])
            scan.assert_not_called()

    def test_authenticated_limits_preserve_normal_requests_and_mcp(self):
        status, payload, _ = call_app(
            self.server.app,
            "POST",
            "/v1/console",
            headers=self.headers(self.user),
            body=b'{"tenant":"org"}',
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(payload)["outcome"], "allowed")
        oversized = b" " * (MAX_API_BODY_BYTES + 1) + b'{"tenant":"org"}'
        status, payload, _ = call_app(
            self.server.app,
            "POST",
            "/v1/console",
            headers=self.headers(self.user),
            body=oversized,
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(payload), {"outcome": "payload_too_large"})
        transport = self.server.mcp.transport
        oversized_mcp = (
            b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{},"pad":"'
            + b"x" * MAX_MCP_BODY_BYTES
            + b'"}'
        )
        status, _, _ = call_app(
            self.server.app,
            "POST",
            "/mcp",
            headers=self.headers(self.agent),
            body=oversized_mcp,
        )
        self.assertEqual(status, 413)
        self.assertEqual(transport.requests, [])
        large_mcp = (
            b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{},"pad":"'
            + b"x" * (256 * 1024)
            + b'"}'
        )
        status, _, _ = call_app(
            self.server.app,
            "POST",
            "/mcp",
            headers=self.headers(self.agent),
            body=large_mcp,
        )
        self.assertEqual(status, 200)
        self.assertEqual(transport.requests[-1][1], large_mcp)
        deep_mcp = ("[" * 5000 + "]" * 5000).encode()
        before = len(transport.requests)
        status, _, _ = call_app(
            self.server.app,
            "POST",
            "/mcp",
            headers=self.headers(self.agent),
            body=deep_mcp,
        )
        self.assertEqual(status, 400)
        self.assertEqual(len(transport.requests), before)
        bad_arguments = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "read_ticket",
                    "arguments": {"task": "a" * 32, "extra": 1},
                },
            }
        ).encode()
        status, _, _ = call_app(
            self.server.app,
            "POST",
            "/mcp",
            headers=self.headers(self.agent),
            body=bad_arguments,
        )
        self.assertEqual(status, 400)
        self.assertEqual(len(transport.requests), before)
        deep_v1 = ("[" * 500 + "]" * 500).encode()
        status, _, _ = call_app(
            self.server.app,
            "POST",
            "/v1/console",
            headers=self.headers(self.user),
            body=deep_v1,
        )
        self.assertEqual(status, 400)

    def test_server_tool_calls_run_off_event_loop(self):
        server = self.server
        calls = []

        def slow_run(*args, **kwargs):
            calls.append(args)
            time.sleep(0.25)
            return {"outcome": "allowed"}

        fake_store = types.SimpleNamespace(run=slow_run)
        cases = {
            "read_ticket": {"task": "a" * 32},
            "propose_refund": {"task": "a" * 32, "amount": 10},
            "execute_refund": {"action": "b" * 32},
        }

        async def measure(name, kwargs):
            ticks = 0
            done = False

            async def ticker():
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.01)

            handle = server.credential.set(self.agent)
            task = asyncio.create_task(ticker())
            try:
                await asyncio.sleep(0.02)
                result = await server.mcp.tools[name](**kwargs)
            finally:
                done = True
                server.credential.reset(handle)
                await task
            return result, ticks

        with patch.object(server, "store", fake_store):
            for name, kwargs in cases.items():
                with self.subTest(tool=name):
                    calls.clear()
                    result, ticks = asyncio.run(asyncio.wait_for(measure(name, kwargs), 5))
                    self.assertEqual(result, {"outcome": "allowed"})
                    self.assertEqual(len(calls), 1)
                    self.assertGreaterEqual(ticks, 8)

    def test_auth_middleware_checks_run_off_event_loop(self):
        server = self.server

        class SlowStore:
            def run(self, token, op, **kwargs):
                time.sleep(0.25)
                return {"outcome": "allowed"}

            def credential_valid(self, token):
                time.sleep(0.25)
                return True

        class DummyApp:
            async def __call__(self, scope, receive, send):
                await send(
                    {"type": "http.response.start", "status": 200, "headers": []}
                )
                await send({"type": "http.response.body", "body": b"ok"})

        middleware = server.AuthMiddleware(DummyApp(), SlowStore(), False)
        for path, token in (("/v1/console", "user-token"), ("/mcp", "agent-token")):
            with self.subTest(path=path):
                status, _, ticks = call_app_with_ticks(
                    middleware,
                    "GET",
                    path,
                    headers=[("Authorization", "Bearer " + token)],
                )
                self.assertEqual(status, 200)
                self.assertGreaterEqual(ticks, 8)

    def test_server_installs_and_enforces_body_limit_middleware(self):
        middleware = [
            item
            for item in self.server.app.user_middleware
            if item.cls is BodyLimitMiddleware
        ]
        self.assertEqual(len(middleware), 1)
        self.assertEqual(middleware[0].kwargs["max_body_bytes"], MAX_API_BODY_BYTES)
        self.assertEqual(
            middleware[0].kwargs["max_mcp_body_bytes"], MAX_MCP_BODY_BYTES
        )
        oversized = b" " * (MAX_API_BODY_BYTES + 1) + b'{"tenant":"org"}'
        status, payload, _ = call_app(
            self.server.app,
            "POST",
            "/v1/console",
            headers=self.headers(self.user),
            body=oversized,
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(payload), {"outcome": "payload_too_large"})

    def test_mcp_body_is_scanned_once_off_event_loop(self):
        original = http_limits_module.check_json_depth
        calls = []

        def slow_check(data, *args, **kwargs):
            calls.append(len(data))
            time.sleep(0.25)
            return original(data, *args, **kwargs)

        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        ).encode()
        with patch.object(http_limits_module, "check_json_depth", slow_check):
            status, _, ticks = call_app_with_ticks(
                self.server.app,
                "POST",
                "/mcp",
                headers=self.headers(self.agent),
                body=body,
            )
        self.assertEqual(status, 200)
        self.assertEqual(calls, [len(body)])
        self.assertGreaterEqual(ticks, 8)


class AgentConcurrencyConfigTests(unittest.TestCase):
    def test_store_default_env_override_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.sqlite"
            admin = secrets.token_urlsafe(32)
            with patch.dict(os.environ):
                os.environ.pop("L3_AGENT_CONCURRENCY", None)
                self.assertEqual(Store(path, admin).max_agent_concurrency, 4)
            for raw, expected in (("1", 1), ("2", 2), ("16", 16)):
                with self.subTest(raw=raw):
                    with patch.dict(os.environ, {"L3_AGENT_CONCURRENCY": raw}):
                        self.assertEqual(
                            Store(path, admin).max_agent_concurrency, expected
                        )
            for raw in ("", "0", "00", "-1", "+2", "1.5", "abc", " 2", "2 ", "\u0662"):
                with self.subTest(raw=raw):
                    with patch.dict(os.environ, {"L3_AGENT_CONCURRENCY": raw}):
                        with self.assertRaisesRegex(
                            RuntimeError, "L3_AGENT_CONCURRENCY"
                        ):
                            Store(path, admin)
            with self.assertRaisesRegex(ValueError, "max_agent_concurrency"):
                Store(path, admin, max_agent_concurrency=0)
            self.assertEqual(Store(path, admin).max_revoke_concurrency, 2)
            self.assertEqual(
                Store(path, admin, max_revoke_concurrency=1).max_revoke_concurrency, 1
            )
            with self.assertRaisesRegex(ValueError, "max_revoke_concurrency"):
                Store(path, admin, max_revoke_concurrency=0)


class ServerThreadIsolationTests(unittest.TestCase):
    """Credential checks and revoke/disable do not share the MCP executor."""

    async def _async_request(self, app, method, path, headers, body=b""):
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        await app(http_scope(method, path, headers), receive, send)
        status = next(
            (m["status"] for m in sent if m["type"] == "http.response.start"),
            None,
        )
        payload = b"".join(
            m.get("body", b"")
            for m in sent
            if m["type"] == "http.response.body"
        )
        return status, payload

    @staticmethod
    def _headers(token):
        return [
            ("Authorization", "Bearer " + token),
            ("Content-Type", "application/json"),
        ]

    def test_saturated_default_executor_does_not_delay_control_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            with load_server_module(Path(tmp)) as server:
                admin = server.admin
                victim = server.store.run(
                    admin,
                    "issue",
                    tenant="victim",
                    id="victim-user",
                    role="user",
                    ttl=3600,
                )["token"]
                server.store.run(
                    admin, "publish", tenant="org", enabled=True, ceiling=500
                )
                user = server.store.run(
                    admin,
                    "issue",
                    tenant="org",
                    id="user",
                    role="user",
                    ttl=3600,
                )["token"]
                agent = server.store.run(
                    admin,
                    "issue",
                    tenant="org",
                    id="agent",
                    role="agent",
                    ttl=3600,
                )["token"]
                server.store.run(
                    admin,
                    "ticket",
                    tenant="org",
                    ticket="case",
                    owner="user",
                    balance=1000,
                )
                task = server.store.run(
                    user,
                    "delegate",
                    ticket="case",
                    agent="agent",
                    ceiling=500,
                    ttl=900,
                )["task"]

                async def scenario():
                    loop = asyncio.get_running_loop()
                    workers = min(32, (os.cpu_count() or 1) + 4)
                    stop = threading.Event()
                    started = 0
                    started_lock = threading.Lock()
                    release = threading.Event()

                    def occupy():
                        nonlocal started
                        with started_lock:
                            started += 1
                        release.wait(5)

                    blockers = [
                        loop.run_in_executor(None, occupy)
                        for _ in range(workers)
                    ]
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with started_lock:
                            if started >= workers:
                                break
                        await asyncio.sleep(0.01)
                    with started_lock:
                        self.assertEqual(started, workers)

                    # MCP tool execution still uses the saturated default pool.
                    queued = loop.run_in_executor(None, time.sleep, 0.05)
                    try:
                        started_at = time.monotonic()
                        disabled = await self._async_request(
                            server.app,
                            "POST",
                            "/v1/disable",
                            self._headers(admin),
                            json.dumps(
                                {"tenant": "victim", "id": "victim-user"}
                            ).encode(),
                        )
                        disable_elapsed = time.monotonic() - started_at
                        started_at = time.monotonic()
                        revoked = await self._async_request(
                            server.app,
                            "POST",
                            "/v1/revoke",
                            self._headers(user),
                            json.dumps({"task": task}).encode(),
                        )
                        revoke_elapsed = time.monotonic() - started_at
                        started_at = time.monotonic()
                        mcp_auth = await self._async_request(
                            server.app,
                            "POST",
                            "/mcp",
                            self._headers(agent),
                            b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}',
                        )
                        mcp_elapsed = time.monotonic() - started_at
                        self.assertFalse(queued.done())
                    finally:
                        release.set()
                        try:
                            await queued
                        except Exception:
                            pass
                        for blocker in blockers:
                            try:
                                await blocker
                            except Exception:
                                pass
                    self.assertEqual(disabled[0], 200, disabled[1])
                    self.assertEqual(json.loads(disabled[1])["outcome"], "allowed")
                    self.assertLess(disable_elapsed, 0.5)
                    self.assertEqual(revoked[0], 200, revoked[1])
                    self.assertEqual(json.loads(revoked[1])["outcome"], "allowed")
                    self.assertLess(revoke_elapsed, 0.5)
                    self.assertEqual(mcp_auth[0], 200, mcp_auth[1])
                    self.assertLess(mcp_elapsed, 0.5)
                    self.assertFalse(stop.is_set())
                    self.assertIsNotNone(victim)

                asyncio.run(asyncio.wait_for(scenario(), 10))

    def test_slow_registry_multi_agent_load_does_not_delay_admin_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with load_server_module(Path(tmp)) as server:
                registry = SlowRegistry(delay=0, fingerprint="fp-agent")
                server.store.registry = registry
                with sqlite3.connect(server.store.path) as db:
                    db.execute(
                        "INSERT OR IGNORE INTO settings VALUES('registry_required')"
                    )
                admin = server.admin
                server.store.run(
                    admin, "publish", tenant="load", enabled=True, ceiling=500
                )
                load_user = server.store.run(
                    admin,
                    "issue",
                    tenant="load",
                    id="load-user",
                    role="user",
                    ttl=3600,
                )["token"]
                server.store.run(
                    admin,
                    "ticket",
                    tenant="load",
                    ticket="case",
                    owner="load-user",
                    balance=100000,
                )
                agents = []
                tasks = []
                for index in range(12):
                    agent_id = f"agent-{index}"
                    token = server.store.run(
                        admin,
                        "issue",
                        tenant="load",
                        id=agent_id,
                        role="agent",
                        key_alias=f"alias-{index}",
                        ttl=3600,
                    )["token"]
                    task = server.store.run(
                        load_user,
                        "delegate",
                        ticket="case",
                        agent=agent_id,
                        ceiling=500,
                        ttl=900,
                    )["task"]
                    agents.append((agent_id, token))
                    tasks.append(task)
                revoke_task = server.store.run(
                    load_user,
                    "delegate",
                    ticket="case",
                    agent="agent-0",
                    ceiling=100,
                    ttl=900,
                )["task"]
                server.store.run(
                    admin, "publish", tenant="other", enabled=True, ceiling=500
                )
                victims = []
                for index in range(12):
                    server.store.run(
                        admin,
                        "issue",
                        tenant="other",
                        id=f"victim-{index}",
                        role="user",
                        ttl=3600,
                    )
                    victims.append(f"victim-{index}")
                registry.delay = 1.0
                tool = server.mcp.tools["read_ticket"]

                async def scenario():
                    stop = asyncio.Event()

                    async def load(agent_id, token, task):
                        handle = server.credential.set(token)
                        try:
                            while not stop.is_set():
                                await tool(task=task)
                        finally:
                            server.credential.reset(handle)

                    runners = []
                    for agent_id, token in agents:
                        for _ in range(4):
                            runners.append(
                                asyncio.create_task(
                                    load(
                                        agent_id,
                                        token,
                                        tasks[
                                            int(agent_id.rsplit("-", 1)[1])
                                        ],
                                    )
                                )
                            )
                    await asyncio.sleep(0.4)
                    disable_times = []
                    for victim in victims:
                        started_at = time.monotonic()
                        status, payload = await self._async_request(
                            server.app,
                            "POST",
                            "/v1/disable",
                            self._headers(admin),
                            json.dumps(
                                {"tenant": "other", "id": victim}
                            ).encode(),
                        )
                        disable_times.append(time.monotonic() - started_at)
                        self.assertEqual(status, 200, payload)
                        self.assertEqual(json.loads(payload)["outcome"], "allowed")
                    started_at = time.monotonic()
                    revoke_status, revoke_payload = await self._async_request(
                        server.app,
                        "POST",
                        "/v1/revoke",
                        self._headers(load_user),
                        json.dumps({"task": revoke_task}).encode(),
                    )
                    revoke_elapsed = time.monotonic() - started_at
                    stop.set()
                    await asyncio.wait_for(
                        asyncio.gather(*runners, return_exceptions=True), 8
                    )
                    return disable_times, revoke_status, revoke_payload, revoke_elapsed

                disable_times, revoke_status, revoke_payload, revoke_elapsed = (
                    asyncio.run(asyncio.wait_for(scenario(), 15))
                )
                self.assertEqual(len(disable_times), 12)
                self.assertLess(max(disable_times), 0.5)
                self.assertLess(
                    sorted(disable_times)[len(disable_times) // 2], 0.25
                )
                self.assertEqual(revoke_status, 200, revoke_payload)
                self.assertEqual(json.loads(revoke_payload)["outcome"], "allowed")
                self.assertLess(revoke_elapsed, 0.5)
                self.assertEqual(
                    server.store.run(
                        agents[0][1], "read", task=revoke_task
                    )["reason"],
                    "inactive_task",
                )

    def test_executors_are_bounded_and_recreated_after_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            with load_server_module(Path(tmp)) as server:
                self.assertEqual(server.AUTH_EXECUTOR_MAX_WORKERS, 8)
                self.assertEqual(server.CONTROL_EXECUTOR_MAX_WORKERS, 8)
                self.assertEqual(server.BODY_SCAN_EXECUTOR_MAX_WORKERS, 2)
                first = server._get_executor("auth", 8, "l3-auth")
                self.assertIs(first, server._get_executor("auth", 8, "l3-auth"))
                self.assertEqual(first._max_workers, 8)
                server.shutdown_executors()
                second = server._get_executor("auth", 8, "l3-auth")
                self.assertIsNot(first, second)
                self.assertEqual(second._max_workers, 8)


class ControlApiLimitTests(unittest.TestCase):
    @staticmethod
    def _headers(token):
        return [
            ("Authorization", "Bearer " + token),
            ("Content-Type", "application/json"),
        ]

    def test_queue_and_console_pagination_http_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with load_server_module(Path(tmp)) as server:
                admin = server.admin
                server.store.run(
                    admin, "publish", tenant="org", enabled=True, ceiling=500
                )
                reviewer = server.store.run(
                    admin,
                    "issue",
                    tenant="org",
                    id="reviewer",
                    role="reviewer",
                    ttl=3600,
                )["token"]
                status, payload, _ = call_app(
                    server.app,
                    "POST",
                    "/v1/queue",
                    headers=self._headers(reviewer),
                    body=b"{}",
                )
                self.assertEqual(status, 200, payload)
                data = json.loads(payload)
                self.assertEqual(data["outcome"], "allowed")
                self.assertEqual(data["pending"], [])
                self.assertEqual(data["pending_limit"], DEFAULT_QUEUE_LIMIT)
                self.assertEqual(data["pending_offset"], 0)
                self.assertFalse(data["pending_truncated"])
                self.assertIsNone(data["pending_next_offset"])
                status, payload, _ = call_app(
                    server.app,
                    "POST",
                    "/v1/console",
                    headers=self._headers(admin),
                    body=json.dumps({"tenant": "org"}).encode(),
                )
                self.assertEqual(status, 200, payload)
                console = json.loads(payload)
                self.assertEqual(console["actions"], [])
                self.assertEqual(
                    console["actions_limit"], DEFAULT_ACTION_LIMIT
                )
                self.assertEqual(console["actions_offset"], 0)
                self.assertFalse(console["actions_truncated"])
                self.assertIsNone(console["actions_next_offset"])
                bad_queue = [
                    {"limit": 0},
                    {"limit": MAX_QUEUE_LIMIT + 1},
                    {"limit": -1},
                    {"limit": 10**9},
                    {"limit": "2"},
                    {"limit": None},
                    {"limit": True},
                    {"limit": [2]},
                    {"offset": -1},
                    {"offset": MAX_PAGE_OFFSET + 1},
                    {"offset": "0"},
                    {"offset": None},
                    {"offset": True},
                    {"offset": [0]},
                    {"extra": 1},
                ]
                for body in bad_queue:
                    with self.subTest(queue_body=body):
                        status, _, _ = call_app(
                            server.app,
                            "POST",
                            "/v1/queue",
                            headers=self._headers(reviewer),
                            body=json.dumps(body).encode(),
                        )
                        self.assertEqual(status, 422, body)
                bad_console = [
                    {"tenant": "org", "action_limit": 0},
                    {"tenant": "org", "action_limit": MAX_ACTION_LIMIT + 1},
                    {"tenant": "org", "action_limit": -1},
                    {"tenant": "org", "action_limit": "2"},
                    {"tenant": "org", "action_limit": None},
                    {"tenant": "org", "action_limit": True},
                    {"tenant": "org", "action_offset": -1},
                    {
                        "tenant": "org",
                        "action_offset": MAX_PAGE_OFFSET + 1,
                    },
                    {"tenant": "org", "action_offset": "0"},
                    {"tenant": "org", "action_offset": True},
                    {"tenant": "org", "extra": 1},
                ]
                for body in bad_console:
                    with self.subTest(console_body=body):
                        status, _, _ = call_app(
                            server.app,
                            "POST",
                            "/v1/console",
                            headers=self._headers(admin),
                            body=json.dumps(body).encode(),
                        )
                        self.assertEqual(status, 422, body)

    def _run_with_1_5s_reader_and_pending_writer(self, server, path, token, body):
        hold = 1.5
        held = threading.Event()
        release = threading.Event()
        writer_ready = threading.Event()
        errors = []

        def reader():
            db = sqlite3.connect(server.store.path, timeout=5, isolation_level=None)
            try:
                db.execute("BEGIN")
                db.execute("SELECT count(*) FROM principals").fetchone()
                held.set()
                release.wait(hold + 5)
                db.execute("ROLLBACK")
            except Exception as error:
                errors.append(error)
            finally:
                db.close()

        def writer():
            db = sqlite3.connect(server.store.path, timeout=5, isolation_level=None)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE principals SET expires=expires WHERE tenant='org' AND id='agent'"
                )
                writer_ready.set()
                db.execute("COMMIT")
            except Exception as error:
                errors.append(error)
            finally:
                db.close()

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        self.assertTrue(held.wait(2))
        writer_thread = threading.Thread(target=writer, daemon=True)
        writer_thread.start()
        self.assertTrue(writer_ready.wait(2))
        time.sleep(0.05)
        timer = threading.Timer(hold, release.set)
        timer.start()
        started = time.monotonic()
        status, payload, _ = call_app(
            server.app,
            "POST",
            path,
            headers=self._headers(token),
            body=json.dumps(body).encode(),
            timeout=10,
        )
        elapsed = time.monotonic() - started
        timer.cancel()
        release.set()
        writer_thread.join(timeout=hold + 5)
        reader_thread.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(payload)["outcome"], "allowed")
        self.assertGreaterEqual(elapsed, hold - 0.3)
        self.assertLess(elapsed, 4.0)

    def test_http_revoke_and_disable_succeed_with_1_5s_reader_and_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            with load_server_module(Path(tmp)) as server:
                admin = server.admin
                server.store.run(
                    admin, "publish", tenant="org", enabled=True, ceiling=500
                )
                user = server.store.run(
                    admin,
                    "issue",
                    tenant="org",
                    id="user",
                    role="user",
                    ttl=3600,
                )["token"]
                agent = server.store.run(
                    admin,
                    "issue",
                    tenant="org",
                    id="agent",
                    role="agent",
                    ttl=3600,
                )["token"]
                server.store.run(
                    admin,
                    "ticket",
                    tenant="org",
                    ticket="case",
                    owner="user",
                    balance=1000,
                )
                task = server.store.run(
                    user,
                    "delegate",
                    ticket="case",
                    agent="agent",
                    ceiling=500,
                    ttl=900,
                )["task"]
                self._run_with_1_5s_reader_and_pending_writer(
                    server, "/v1/revoke", user, {"task": task}
                )
                self.assertEqual(
                    server.store.run(agent, "read", task=task)["reason"],
                    "inactive_task",
                )
                self._run_with_1_5s_reader_and_pending_writer(
                    server, "/v1/disable", admin, {"tenant": "org", "id": "agent"}
                )
                self.assertEqual(
                    server.store.run(agent, "read", task=task)["reason"],
                    "unauthenticated",
                )
                events = server.store.run(
                    admin, "audit", tenant="org", after=0
                )["events"]
                self.assertTrue(
                    any(
                        event["op"] == "revoke"
                        and event["actor"] == "user"
                        and event["task"] == task
                        and event["outcome"] == "allowed"
                        for event in events
                    )
                )
                self.assertTrue(
                    any(
                        event["op"] == "disable"
                        and event["actor"] == "admin"
                        and event["outcome"] == "allowed"
                        for event in events
                    )
                )


    def test_busy_revoke_is_a_429_that_says_retry_and_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp, load_server_module(Path(tmp)) as server:
            store, admin = server.store, server.admin
            user = store.run(
                admin, "issue", tenant="org", id="user", role="user", ttl=3600
            )["token"]
            task = "0" * 32

            def revoke():
                status, payload, sent = call_app(
                    server.app,
                    "POST",
                    "/v1/revoke",
                    headers=ServerRequestTests.headers(user),
                    body=json.dumps({"task": task}).encode(),
                    timeout=20,
                )
                return status, json.loads(payload), dict(sent[0]["headers"])

            slots = sys.modules[type(store).__module__]._AGENT_SLOTS
            key = (os.path.realpath(store.path), "revoke", "org", "user")
            for _ in range(store.max_revoke_concurrency):
                self.assertTrue(slots.acquire(key, store.max_revoke_concurrency))
            try:
                for _ in range(3):
                    status, body, headers = revoke()
                    self.assertEqual(status, 429)
                    self.assertEqual(body["detail"], "busy_not_applied")
                    self.assertIn("8094", body["hint"])
                    self.assertEqual(headers[b"retry-after"], b"1")
            finally:
                for _ in range(store.max_revoke_concurrency):
                    slots.release(key)
            status, body, _ = revoke()
            self.assertEqual((status, body["detail"]), (403, "unknown_task"))
            events = store.run(admin, "audit", tenant="org", after=0)["events"]
            self.assertEqual(
                [
                    (e["actor"], e["task"], e["outcome"])
                    for e in events
                    if e["op"] == "revoke"
                ],
                [("user", task, "agent_busy"), ("user", task, "unknown_task")],
            )

    def test_refused_credential_of_a_disabled_identity_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp, load_server_module(Path(tmp)) as server:
            store, admin = server.store, server.admin

            def issue(name, role="agent"):
                return store.run(
                    admin, "issue", tenant="org", id=name, role=role, ttl=3600
                )["token"]

            def post(path, token):
                return call_app(
                    server.app,
                    "POST",
                    path,
                    headers=ServerRequestTests.headers(token),
                    body=b"{}",
                    timeout=20,
                )[0]

            def recorded():
                return [
                    (e["actor"], e["op"])
                    for e in store.run(admin, "audit", tenant="org", after=0)["events"]
                    if e["outcome"] == "disabled_credential"
                ]

            paths = {"api": "/v1/queue", "mcp": "/mcp", "control": "/v1/revoke"}
            tokens = {name: issue(name) for name in paths}
            rotated = issue("rotated")
            store.run(admin, "rotate", tenant="org", id="rotated", ttl=3600)
            for name in paths:
                store.run(admin, "disable", tenant="org", id=name)
            for name, path in paths.items():
                for _ in range(3):
                    self.assertEqual(post(path, tokens[name]), 403)
                self.assertEqual(post(path, rotated), 403)
                self.assertEqual(post(path, "unknown"), 403)
            once = [(name, "authenticate") for name in paths]
            self.assertEqual(recorded(), once)
            # Again after the interval; a locked database only loses the record.
            store._refusal_next.clear()
            with closing(sqlite3.connect(store.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                started = time.monotonic()
                self.assertEqual(post("/v1/queue", tokens["api"]), 403)
                self.assertLess(time.monotonic() - started, 2)
                writer.rollback()
            self.assertEqual(recorded(), once)
            store._refusal_next.clear()
            self.assertEqual(post("/v1/queue", tokens["api"]), 403)
            self.assertEqual(recorded(), once + [("api", "authenticate")])

    def test_locked_database_is_a_503_that_applied_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, load_server_module(Path(tmp)) as server:
            token = server.store.run(
                server.admin, "issue", tenant="org", id="user", role="user", ttl=3600
            )["token"]

            def call(op, body):
                status, payload, sent = call_app(
                    server.app,
                    "POST",
                    "/v1/" + op,
                    headers=ServerRequestTests.headers(server.admin),
                    body=json.dumps(body).encode(),
                    timeout=20,
                )
                headers = dict(sent[0]["headers"])
                return status, headers.get(b"retry-after"), json.loads(payload)

            busy = (503, b"1", {"detail": "busy_not_applied"})
            target = {"tenant": "org", "id": "user"}
            with closing(sqlite3.connect(server.store.path)) as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM principals").fetchall()
                with patch.object(server, "CONTROL_OPERATION_BUDGET_SECONDS", 0.5):
                    self.assertEqual(call("disable", target), busy)
                reader.rollback()
                self.assertTrue(server.store.credential_valid(token))
                # Locked against readers too: refused while checking the credential.
                reader.execute("BEGIN EXCLUSIVE")
                self.assertEqual(call("policies", {"tenant": "org"}), busy)
            self.assertEqual(call("disable", target)[0], 200)
            self.assertFalse(server.store.credential_valid(token))


class VolumeLockTests(unittest.TestCase):
    def _start_store_process(self, path):
        code = (
            "import sys\n"
            "from store import Store\n"
            "store = Store(sys.argv[1], 'x' * 40)\n"
            "print('READY', flush=True)\n"
            "sys.stdin.readline()\n"
            "store.close()\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [
                str(ROOT / "control-plane/tasks"),
                str(ROOT / "trust-engine"),
                env.get("PYTHONPATH", ""),
            ]
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        def cleanup():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass

        self.addCleanup(cleanup)
        lines = []
        reader = threading.Thread(
            target=lambda: lines.append(proc.stdout.readline()), daemon=True
        )
        reader.start()
        reader.join(5)
        detail = proc.stderr.read() if proc.poll() is not None else ""
        self.assertTrue(
            lines and lines[0].strip() == "READY", (lines, detail)
        )
        return proc

    def test_second_process_same_volume_fails_and_releases_on_exit_or_sigkill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "tasks.sqlite"
            admin = "x" * 40
            holder = self._start_store_process(db_path)
            with self.assertRaisesRegex(VolumeLockError, "already locked"):
                Store(db_path, admin)
            other_dir = root / "other"
            other_dir.mkdir()
            other = Store(other_dir / "tasks.sqlite", admin)
            other.close()
            with self.assertRaises(SystemExit) as caught:
                load_server_module(
                    root, extra_env={"L3_DB": str(db_path)}
                )
            self.assertIn("already locked", str(caught.exception))
            holder.kill()
            self.assertEqual(holder.wait(timeout=5), -signal.SIGKILL)
            recovered = Store(db_path, admin)
            recovered.close()

            holder = self._start_store_process(db_path)
            with self.assertRaisesRegex(VolumeLockError, "already locked"):
                Store(db_path, admin)
            holder.stdin.write("\n")
            holder.stdin.flush()
            self.assertEqual(holder.wait(timeout=5), 0)
            graceful = Store(db_path, admin)
            graceful.close()

            # A stale lock file without a live holder never blocks startup.
            (root / LOCK_FILENAME).write_text("stale")
            stale = Store(db_path, admin)
            stale.close()


class EmergencyControlTests(unittest.TestCase):
    def _start_server(self, responses):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        requests = []
        logs = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(length)
                requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("authorization"),
                        "body": json.loads(raw or b"{}"),
                    }
                )
                status, payload = responses.pop(0)
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                logs.append(args)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1], requests

    def _run(self, payload, port):
        from contextlib import redirect_stderr, redirect_stdout

        output = io.StringIO()
        errors = io.StringIO()
        stdin = io.StringIO(
            payload if isinstance(payload, str) else json.dumps(payload)
        )
        with patch.object(
            emergency_control_module,
            "BASE_URL",
            f"http://127.0.0.1:{port}",
        ), patch.object(sys, "stdin", stdin), redirect_stdout(
            output
        ), redirect_stderr(errors):
            rc = emergency_control_module.main()
        return rc, output.getvalue(), errors.getvalue()

    def test_revoke_and_disable_via_in_container_api_without_command_line_token(self):
        port, requests = self._start_server(
            [
                (200, b'{"outcome":"allowed"}'),
                (200, b'{"outcome":"allowed"}'),
                (403, b'{"detail":"unauthenticated"}'),
            ]
        )
        token = "SYNTHETIC-EMERGENCY-TOKEN-VALUE"
        task = "a" * 32
        rc, out, err = self._run(
            {
                "op": "revoke",
                "token": token,
                "body": {"task": task, "tenant": "acme"},
            },
            port,
        )
        self.assertEqual(rc, 0)
        self.assertIn('"allowed"', out)
        self.assertNotIn(token, out + err)
        self.assertEqual(requests[0]["path"], "/v1/revoke")
        self.assertEqual(
            requests[0]["authorization"], "Bearer " + token
        )
        self.assertEqual(
            requests[0]["body"], {"task": task, "tenant": "acme"}
        )
        rc, out, err = self._run(
            {
                "op": "disable",
                "token": token,
                "body": {"tenant": "acme", "id": "support"},
            },
            port,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(requests[1]["path"], "/v1/disable")
        self.assertEqual(
            requests[1]["body"], {"tenant": "acme", "id": "support"}
        )
        rc, out, err = self._run(
            {
                "op": "disable",
                "token": token,
                "body": {"tenant": "acme", "id": "support"},
            },
            port,
        )
        self.assertEqual(rc, 1)
        self.assertIn("unauthenticated", out)
        self.assertNotIn(token, out + err)

    def test_rejects_invalid_inputs_before_any_http_request(self):
        port, requests = self._start_server([])
        token = "SYNTHETIC-EMERGENCY-TOKEN-VALUE"
        invalid = [
            "not-json",
            {"op": "delete", "token": token, "body": {}},
            {"op": "revoke", "token": "", "body": {"task": "a" * 32}},
            {"op": "revoke", "token": token, "body": {}},
            {
                "op": "revoke",
                "token": token,
                "body": {"task": "a" * 32, "extra": 1},
            },
            {
                "op": "disable",
                "token": token,
                "body": {"tenant": "acme"},
            },
            {
                "op": "revoke",
                "token": token,
                "body": {"task": "a" * 32},
                "extra": True,
            },
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                rc, out, err = self._run(payload, port)
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertNotIn(token, err)
        self.assertEqual(requests, [])

    def _run_emergency_subprocess(self, payload, port):
        program = (
            "import sys; "
            f"sys.path.insert(0, {str(ROOT / 'control-plane/tasks')!r}); "
            "import emergency_control as module; "
            f"module.BASE_URL = 'http://127.0.0.1:{port}'; "
            "raise SystemExit(module.main())"
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if key.lower()
            not in (
                "http_proxy",
                "https_proxy",
                "all_proxy",
                "no_proxy",
            )
        }
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [sys.executable, "-c", program],
            input=text,
            text=True,
            capture_output=True,
            timeout=15,
            env=env,
        )

    def test_invalid_credentials_exit_2_without_echo_or_request(self):
        port, requests = self._start_server([])
        base = "SYNTHETIC-EMERGENCY-CREDENTIAL-0123456789"
        cases = (
            ("middle-lf", base[:12] + "\n" + base[12:]),
            ("trailing-lf", base + "\n"),
            ("middle-cr", base[:12] + "\r" + base[12:]),
            ("trailing-cr", base + "\r"),
            ("middle-crlf", base[:12] + "\r\n" + base[12:]),
            ("trailing-crlf", base + "\r\n"),
            ("nul", base[:12] + "\x00" + base[12:]),
            ("tab", base[:12] + "\t" + base[12:]),
            ("chinese", base[:12] + "中文" + base[12:]),
            ("empty", ""),
            ("none", None),
            ("number", 12345),
            ("list", [base]),
        )
        for label, token in cases:
            with self.subTest(label=label):
                result = self._run_emergency_subprocess(
                    {
                        "op": "revoke",
                        "token": token,
                        "body": {"task": "a" * 32},
                    },
                    port,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr,
                    emergency_control_module.CREDENTIAL_ERROR + "\n",
                )
                self.assertNotIn("Traceback", result.stderr)
                output = result.stdout + result.stderr
                for segment in re.split(r"[\s\x00-\x1f]+", base):
                    if segment:
                        self.assertNotIn(segment, output)
                if isinstance(token, str) and token:
                    self.assertNotIn(token, output)
                if isinstance(token, str) and "中文" in token:
                    self.assertNotIn("中文", output)
        result = self._run_emergency_subprocess(
            {"op": "revoke", "body": {"task": "a" * 32}}, port
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr, emergency_control_module.CREDENTIAL_ERROR + "\n"
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(requests, [])

    def test_old_credentials_are_sent_as_is_and_stop_still_works(self):
        tokens = [
            "old",
            "  old key  ",
            "x" * 100,
            "SYNTHETIC-EMERGENCY-TOKEN-VALUE",
        ]
        port, requests = self._start_server(
            [(200, b'{"outcome":"allowed"}') for _ in tokens]
        )
        for token in tokens:
            with self.subTest(token=token):
                result = self._run_emergency_subprocess(
                    {
                        "op": "revoke",
                        "token": token,
                        "body": {"task": "a" * 32},
                    },
                    port,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('"allowed"', result.stdout)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn(token, result.stdout + result.stderr)
        self.assertEqual(
            [request["authorization"] for request in requests],
            ["Bearer " + token for token in tokens],
        )

    def test_server_errors_do_not_echo_submitted_content_or_credential(self):
        token = "SYNTHETIC-422-TOKEN-0123456789"
        task = "SYNTHETIC-TASK-0123456789abcdef"
        body = json.dumps(
            {
                "detail": [
                    {
                        "loc": ["body", "task"],
                        "msg": "string_pattern_mismatch",
                        "input": task,
                    },
                    {
                        "loc": ["body", "token"],
                        "msg": "bad",
                        "input": token,
                    },
                ],
                "echo": {"token": token, "task": task},
            }
        ).encode()
        port, requests = self._start_server([(422, body)])
        result = self._run_emergency_subprocess(
            {"op": "revoke", "token": token, "body": {"task": task}}, port
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        output = result.stdout + result.stderr
        self.assertNotIn(token, output)
        self.assertNotIn(task, output)
        self.assertNotIn("input", output)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["authorization"], "Bearer " + token)
        port, requests = self._start_server(
            [(200, json.dumps({"outcome": "allowed", "token": token}).encode())]
        )
        result = self._run_emergency_subprocess(
            {"op": "revoke", "token": token, "body": {"task": task}}, port
        )
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(token, result.stdout + result.stderr)


class ServiceConfigTests(unittest.TestCase):
    def _write_fake_docker(self, tmp_path, script):
        behavior = tmp_path / "docker.real"
        behavior.write_text(script)
        behavior.chmod(0o755)
        docker = tmp_path / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            'behavior="' + str(behavior) + '"\n'
            'if [ "$1" = "run" ]; then\n'
            "  cidfile=\n"
            "  name=\n"
            "  managed=\n"
            "  instance=\n"
            "  service=\n"
            "  volume=\n"
            "  prev=\n"
            '  for arg in "$@"; do\n'
            '    case "$arg" in\n'
            "      --cidfile=*) cidfile=${arg#--cidfile=} ;;\n"
            "      --name=*) name=${arg#--name=} ;;\n"
            "      --label=sovereignai.l3.managed=*) managed=${arg#--label=sovereignai.l3.managed=} ;;\n"
            "      --label=sovereignai.l3.instance=*) instance=${arg#--label=sovereignai.l3.instance=} ;;\n"
            "      --label=sovereignai.l3.service=*) service=${arg#--label=sovereignai.l3.service=} ;;\n"
            "    esac\n"
            '    if [ "$prev" = "--cidfile" ]; then cidfile=$arg; fi\n'
            '    if [ "$prev" = "--name" ]; then name=$arg; fi\n'
            '    if [ "$prev" = "--label" ]; then\n'
            '      case "$arg" in\n'
            "        sovereignai.l3.managed=*) managed=${arg#*=} ;;\n"
            "        sovereignai.l3.instance=*) instance=${arg#*=} ;;\n"
            "        sovereignai.l3.service=*) service=${arg#*=} ;;\n"
            "      esac\n"
            "    fi\n"
            '    if [ "$prev" = "-v" ]; then\n'
            '      case "$arg" in *:/home/nonroot) volume=${arg%:/home/nonroot} ;; esac\n'
            "    fi\n"
            "    prev=$arg\n"
            "  done\n"
            '  if [ -n "$cidfile" ] && [ -n "$name" ]; then\n'
            '    printf "fakecid-%s\\n" "$name" > "$cidfile"\n'
            "  fi\n"
            '  if [ -n "$name" ] && [ -n "$instance" ]; then\n'
            '    meta="${DOCKER_FAKE_LOG}.meta"\n'
            '    mkdir -p "$meta" 2>/dev/null || true\n'
            '    for cid in "fakecid-$name" "cid-$name" "$name"; do\n'
            '      printf "/%s|%s|%s|%s|%s\\n" "$name" "$managed" "$instance" "$service" "$volume" > "$meta/$cid"\n'
            "    done\n"
            "  fi\n"
            "fi\n"
            'if [ "$1" = "inspect" ]; then\n'
            "  inspect_cid=\n"
            "  inspect_format=\n"
            "  inspect_prev=\n"
            '  for arg in "$@"; do\n'
            '    if [ "$inspect_prev" = "-f" ]; then inspect_format=$arg; fi\n'
            '    case "$arg" in -f|--format) ;; *) inspect_cid=$arg ;; esac\n'
            "    inspect_prev=$arg\n"
            "  done\n"
            '  case "$inspect_format" in\n'
            "    *SOVEREIGNAI-L3-LABELS*)\n"
            '      if [ "${FAKE_INSPECT_EXIT+x}" = x ]; then\n'
            '        exit "$FAKE_INSPECT_EXIT"\n'
            "      fi\n"
            '      if [ -n "${FAKE_INSPECT_OTHER_CID:-}" ] && [ "$inspect_cid" = "$FAKE_INSPECT_OTHER_CID" ]; then\n'
            "        printf 'SOVEREIGNAI-L3-LABELS\\n/other-container\\ntrue\\nother-instance\\nserver\\n'\n"
            "        exit 0\n"
            "      fi\n"
            '      meta="${DOCKER_FAKE_LOG}.meta"\n'
            "      stored_name=\n"
            "      stored_managed=\n"
            "      stored_instance=\n"
            "      stored_service=\n"
            '      if [ -f "$meta/$inspect_cid" ]; then\n'
            '        stored=$(cat "$meta/$inspect_cid")\n'
            '        stored_name=${stored%%|*}\n'
            '        rest=${stored#*|}\n'
            '        stored_managed=${rest%%|*}\n'
            '        rest=${rest#*|}\n'
            '        stored_instance=${rest%%|*}\n'
            '        rest=${rest#*|}\n'
            '        stored_service=${rest%%|*}\n'
            "      fi\n"
            '      [ "${FAKE_INSPECT_NAME+x}" = x ] && stored_name=$FAKE_INSPECT_NAME\n'
            '      [ "${FAKE_INSPECT_MANAGED+x}" = x ] && stored_managed=$FAKE_INSPECT_MANAGED\n'
            '      [ "${FAKE_INSPECT_INSTANCE+x}" = x ] && stored_instance=$FAKE_INSPECT_INSTANCE\n'
            '      [ "${FAKE_INSPECT_SERVICE+x}" = x ] && stored_service=$FAKE_INSPECT_SERVICE\n'
            "      printf 'SOVEREIGNAI-L3-LABELS\\n%s\\n%s\\n%s\\n%s\\n' \"$stored_name\" \"$stored_managed\" \"$stored_instance\" \"$stored_service\"\n"
            "      exit 0\n"
            "      ;;\n"
            "    *SOVEREIGNAI-L3-IDENTITY*)\n"
            '      if [ "${FAKE_IDENTITY_EXIT+x}" = x ]; then\n'
            '        exit "$FAKE_IDENTITY_EXIT"\n'
            "      fi\n"
            '      meta="${DOCKER_FAKE_LOG}.meta"\n'
            "      stored_name=\n"
            "      stored_managed=\n"
            "      stored_instance=\n"
            "      stored_service=\n"
            "      stored_volume=\n"
            '      if [ -f "$meta/$inspect_cid" ]; then\n'
            '        stored=$(cat "$meta/$inspect_cid")\n'
            '        stored_name=${stored%%|*}\n'
            '        rest=${stored#*|}\n'
            '        stored_managed=${rest%%|*}\n'
            '        rest=${rest#*|}\n'
            '        stored_instance=${rest%%|*}\n'
            '        rest=${rest#*|}\n'
            '        stored_service=${rest%%|*}\n'
            '        rest=${rest#*|}\n'
            '        stored_volume=${rest%%|*}\n'
            "      fi\n"
            '      [ "${FAKE_IDENTITY_NAME+x}" = x ] && stored_name=$FAKE_IDENTITY_NAME\n'
            '      [ "${FAKE_IDENTITY_MANAGED+x}" = x ] && stored_managed=$FAKE_IDENTITY_MANAGED\n'
            '      [ "${FAKE_IDENTITY_INSTANCE+x}" = x ] && stored_instance=$FAKE_IDENTITY_INSTANCE\n'
            '      [ "${FAKE_IDENTITY_SERVICE+x}" = x ] && stored_service=$FAKE_IDENTITY_SERVICE\n'
            '      [ "${FAKE_IDENTITY_VOLUME+x}" = x ] && stored_volume=$FAKE_IDENTITY_VOLUME\n'
            '      fake_ip="${FAKE_SERVER_IP:-172.30.0.5}"\n'
            '      if [ -n "${FAKE_SERVER_IP_FILE:-}" ] && [ -f "$FAKE_SERVER_IP_FILE" ]; then fake_ip=$(cat "$FAKE_SERVER_IP_FILE"); fi\n'
            "      printf 'SOVEREIGNAI-L3-IDENTITY\\n%s\\n%s\\n%s\\n%s\\n%s\\n%s\\n' \"$stored_name\" \"$stored_managed\" \"$stored_instance\" \"$stored_service\" \"$stored_volume\" \"$fake_ip\"\n"
            "      exit 0\n"
            "      ;;\n"
            "    *NetworkSettings.Networks*)\n"
            '      fake_ip="${FAKE_SERVER_IP:-172.30.0.5}"\n'
            '      if [ -n "${FAKE_SERVER_IP_FILE:-}" ] && [ -f "$FAKE_SERVER_IP_FILE" ]; then fake_ip=$(cat "$FAKE_SERVER_IP_FILE"); fi\n'
            '      printf "%s\\n" "$fake_ip"\n'
            "      exit 0\n"
            "      ;;\n"
            "  esac\n"
            "fi\n"
            'exec "$behavior" "$@"\n'
        )
        docker.chmod(0o755)
        return docker

    def _fake_docker(self, tmp_path, internal="true"):
        log = tmp_path / "docker.log"
        docker = self._write_fake_docker(
            tmp_path,
            "#!/bin/sh\n"
            + FAKE_DOCKER_LOG_SNIPPET
            + 'fake_log_line "ENV L3_AGENT_CONCURRENCY=${L3_AGENT_CONCURRENCY-unset}"\n'
            + FAKE_DOCKER_CIDFILE_SNIPPET
            + 'case " $* " in\n'
            '  *" inspect -f {{.Internal}} "*) echo ' + internal + ' ;;\n'
            '  *" ps "*"com.docker.compose.service=langfuse"*) echo fake-langfuse ;;\n'
            '  *" inspect -f "*"NetworkSettings.Networks"*) echo 172.30.0.5 ;;\n'
            '  *" /tasks/server.py "*) sleep 0.2 ;;\n'
            "esac\n"
            "exit 0\n"
        )
        return log

    def test_l3_serve_requires_explicit_volume(self):
        root = Path(__file__).resolve().parents[1]
        env = {k: v for k, v in os.environ.items() if k != "L3_VOLUME"}
        env["L3_ADMIN"] = secrets.token_urlsafe(32)
        result = subprocess.run(
            ["sh", str(root / "control-plane/tasks/run.sh"), "l3-serve"],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("L3_VOLUME", result.stderr + result.stdout)
        env["L3_VOLUME"] = ""
        result = subprocess.run(
            ["sh", str(root / "control-plane/tasks/run.sh"), "l3-serve"],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("L3_VOLUME", result.stderr + result.stdout)

    def _run_l3_serve(self, tmp_path, script, env_extra=None, shell="sh", timeout=10):
        self._write_fake_docker(tmp_path, script)
        log = tmp_path / "docker.log"
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "L3_ADMIN",
                "L3_REGISTRY_DSN",
                "L3_REGISTRY_PROJECT",
                "L3_MCP_KEY",
                "L3_LF_PUBLIC_KEY",
                "L3_LF_SECRET_KEY",
                "L3_AGENT_CONCURRENCY",
                "L3_NAME",
                "L3_NETWORK",
                "L3_PROXY_MAX_RESTARTS",
                "L3_PROXY_RESTART_DELAY_SECONDS",
                "L3_DOCKER_PS_TIMEOUT",
                "LANGFUSE_PUBLIC_KEY",
                "LF_PUBLIC",
                "LLMOPS_ENV_FILE",
            )
        }
        env.update(
            PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
            DOCKER_FAKE_LOG=str(log),
            L3_ADMIN=secrets.token_urlsafe(32),
            L3_VOLUME="l3-unit-" + secrets.token_hex(3),
            L3_PORT="18093",
            LLMOPS_ENV_FILE=str(tmp_path / ".env"),
        )
        if env_extra:
            for key, value in env_extra.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        started = time.monotonic()
        result = subprocess.run(
            [shell, str(ROOT / "control-plane/tasks/run.sh"), "l3-serve"],
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        elapsed = time.monotonic() - started
        lines = log.read_text().splitlines() if log.exists() else []
        return result, lines, elapsed

    def _shells(self):
        shells = ["sh"]
        dash = shutil.which("dash")
        if dash:
            shells.append(dash)
        return shells

    def _normal_fake_docker(self, body=""):
        return (
            "#!/bin/sh\n"
            + FAKE_DOCKER_LOG_SNIPPET
            + FAKE_DOCKER_CIDFILE_SNIPPET
            + 'case " $* " in\n'
            '  *" inspect -f {{.Internal}} "*) echo true ;;\n'
            '  *" ps "*"com.docker.compose.service=langfuse"*) echo fake-langfuse ;;\n'
            '  *" inspect -f "*"NetworkSettings.Networks"*) echo 172.30.0.5 ;;\n'
            "esac\n"
            + body
            + "exit 0\n"
        )

    def test_missing_config_fails_before_creating_resources(self):
        script = self._normal_fake_docker()
        for shell in self._shells():
            with self.subTest(shell=shell):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    result, lines, _ = self._run_l3_serve(
                        tmp_path,
                        script,
                        env_extra={"L3_MCP_KEY": ""},
                        shell=shell,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("L3_MCP_KEY", result.stderr + result.stdout)
                    self.assertEqual(lines, [])

    def test_bad_settings_fail_before_any_docker_command(self):
        for env, message in (
            ({"L3_PORT": "0"}, "L3_PORT must be a port"),
            ({"L3_PORT": "65535"}, "L3_CONTROL_PORT must be a port"),
            ({"L3_PORT": "abc"}, "L3_PORT must be a port"),
            ({"L3_PORT": "8093-8095"}, "L3_PORT must be a port"),
            ({"L3_PORT": "0.0.0.0:8093"}, "L3_PORT must be a port"),
            ({"L3_CONTROL_PORT": "18093"}, "must differ"),
            ({"L3_NAME": "x"}, "L3_NAME is not supported"),
            ({"L3_NETWORK": "x"}, "L3_NETWORK is not supported"),
            ({"L3_PROJECT": "Not Compose"}, "L3_PROJECT must be"),
            ({"L3_PROJECT": "same", "L3_REGISTRY_PROJECT": "same"}, "must differ"),
            ({"L3_ADMIN": "short-pass"}, "L3_ADMIN must have at least 32"),
            ({"L3_ADMIN": "x" * 31}, "L3_ADMIN must have at least 32"),
            *(
                ({"L3_AGENT_CONCURRENCY": value}, "L3_AGENT_CONCURRENCY must be")
                for value in ("0", "", "abc", "-1", "1.5", " 8", "\u0668", "9" * 5000)
            ),
        ):
            with self.subTest(env), tempfile.TemporaryDirectory() as tmp:
                result, lines, _ = self._run_l3_serve(
                    Path(tmp),
                    self._normal_fake_docker(),
                    env_extra={"SOVEREIGNAI_IMAGES": "dhi", **env},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("short-pass", result.stderr)
                self.assertEqual(lines, [])

    def test_valid_settings_reach_docker(self):
        for env in ({}, {"L3_AGENT_CONCURRENCY": "8"}, {"L3_ADMIN": "x" * 32}):
            with self.subTest(env), tempfile.TemporaryDirectory() as tmp:
                _, lines, _ = self._run_l3_serve(
                    Path(tmp),
                    "#!/bin/sh\n" + FAKE_DOCKER_LOG_SNIPPET + "exit 1\n",
                    env_extra={"SOVEREIGNAI_IMAGES": "dhi", **env},
                )
                self.assertTrue(lines)

    ADMIN_RULE_MESSAGE = (
        "L3_ADMIN must have at least 32 visible ASCII characters (0x21 to 0x7E); "
        "nothing was changed"
    )

    def _bad_admin_values(self):
        return (
            ("unset", None),
            ("empty", ""),
            ("31x", "x" * 31),
            ("32-chinese", "中" * 32),
            ("32x-trailing-lf", "x" * 32 + "\n"),
            ("leading-space", " " + "SYNTHETIC-SPACE-" + "x" * 20),
            ("middle-space", "SYNTHETIC" + " " + "x" * 30),
            ("trailing-space", "SYNTHETIC-SPACE-" + "x" * 20 + " "),
            ("tab", "SYNTHETIC\t" + "x" * 30),
            ("cr", "SYNTHETIC\r" + "x" * 30),
            ("cjk-mixed", "SYNTHETIC-" + "x" * 20 + "中" + "x" * 7),
        )

    def _good_admin_values(self):
        return (
            ("32x", "x" * 32),
            ("visible-ascii", "".join(chr(c) for c in range(0x21, 0x41))),
            ("token_urlsafe", secrets.token_urlsafe(32)),
        )

    def _serve_env(self, tmp_path, env_extra=None):
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "L3_ADMIN",
                "L3_REGISTRY_DSN",
                "L3_REGISTRY_PROJECT",
                "L3_MCP_KEY",
                "L3_LF_PUBLIC_KEY",
                "L3_LF_SECRET_KEY",
                "L3_AGENT_CONCURRENCY",
                "L3_NAME",
                "L3_NETWORK",
                "L3_PROXY_MAX_RESTARTS",
                "L3_PROXY_RESTART_DELAY_SECONDS",
                "L3_DOCKER_PS_TIMEOUT",
                "LANGFUSE_PUBLIC_KEY",
                "LF_PUBLIC",
                "LLMOPS_ENV_FILE",
                "L3_VOLUME",
                "L3_PORT",
                "L3_CONTROL_PORT",
                "L3_PROJECT",
            )
        }
        env.update(
            PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
            DOCKER_FAKE_LOG=str(tmp_path / "docker.log"),
            L3_ADMIN=secrets.token_urlsafe(32),
            L3_VOLUME="l3-unit-" + secrets.token_hex(3),
            L3_PORT="18093",
            LLMOPS_ENV_FILE=str(tmp_path / ".env"),
        )
        if env_extra:
            for key, value in env_extra.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        return env

    def test_l3_admin_rule_for_serve_and_server(self):
        for label, value in self._bad_admin_values():
            with self.subTest(mode="launch", label=label):
                with tempfile.TemporaryDirectory() as tmp:
                    result, lines, _ = self._run_l3_serve(
                        Path(tmp),
                        self._normal_fake_docker(),
                        env_extra={"SOVEREIGNAI_IMAGES": "dhi", "L3_ADMIN": value},
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(self.ADMIN_RULE_MESSAGE, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    if isinstance(value, str) and value:
                        self.assertNotIn(value, result.stdout + result.stderr)
                    self.assertEqual(lines, [])
            with self.subTest(mode="server", label=label):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(RuntimeError) as caught:
                        load_server_module(
                            Path(tmp), extra_env={"L3_ADMIN": value}
                        )
                    self.assertIn(self.ADMIN_RULE_MESSAGE, str(caught.exception))
                    if isinstance(value, str) and value:
                        self.assertNotIn(value, str(caught.exception))
        for label, value in self._good_admin_values():
            with self.subTest(mode="launch", label=label):
                with tempfile.TemporaryDirectory() as tmp:
                    _, lines, _ = self._run_l3_serve(
                        Path(tmp),
                        "#!/bin/sh\n" + FAKE_DOCKER_LOG_SNIPPET + "exit 1\n",
                        env_extra={"SOVEREIGNAI_IMAGES": "dhi", "L3_ADMIN": value},
                    )
                    self.assertTrue(lines)
            with self.subTest(mode="server", label=label):
                with tempfile.TemporaryDirectory() as tmp:
                    with load_server_module(
                        Path(tmp), extra_env={"L3_ADMIN": value}
                    ) as server:
                        self.assertEqual(server.admin, value)

    def test_l3_admin_from_file_command_substitution_is_not_trimmed(self):
        secret = "SYNTHETIC-FILE-" + "x" * 24
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._write_fake_docker(
                tmp_path,
                "#!/bin/sh\n" + FAKE_DOCKER_LOG_SNIPPET + "exit 1\n",
            )
            log = tmp_path / "docker.log"
            for label, content, accepted in (
                ("trailing-lf-stripped", secret + "\n", True),
                ("trailing-crlf-left-cr", secret + "\r\n", False),
                (
                    "middle-lf-preserved",
                    secret[:12] + "\n" + secret[12:] + "\n",
                    False,
                ),
            ):
                with self.subTest(label=label):
                    if log.exists():
                        log.unlink()
                    secret_path = tmp_path / "secret"
                    secret_path.write_text(content, encoding="utf-8")
                    env = self._serve_env(tmp_path)
                    env.pop("L3_ADMIN", None)
                    env["SOVEREIGNAI_IMAGES"] = "dhi"
                    result = subprocess.run(
                        [
                            "sh",
                            "-c",
                            'L3_ADMIN="$(cat "$1")"; export L3_ADMIN; '
                            'exec sh "$2" l3-serve',
                            "sh",
                            str(secret_path),
                            str(ROOT / "control-plane/tasks/run.sh"),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        timeout=10,
                    )
                    lines = log.read_text().splitlines() if log.exists() else []
                    if accepted:
                        self.assertTrue(lines, result.stderr)
                        self.assertNotEqual(result.returncode, 0)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(
                            self.ADMIN_RULE_MESSAGE, result.stderr
                        )
                        self.assertEqual(lines, [])
                    self.assertNotIn(secret, result.stdout + result.stderr)

    def _write_fake_mcp_package(self, root):
        package = root / "fake_site" / "mcp"
        (package / "server").mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "server" / "__init__.py").write_text("")
        (package / "server" / "mcpserver.py").write_text(
            "from contextlib import asynccontextmanager\n"
            "\n"
            "\n"
            "class _Transport:\n"
            "    def __init__(self):\n"
            "        self.router = type(\n"
            '            "Router", (), {"lifespan_context": self._lifespan}\n'
            "        )()\n"
            "\n"
            "    @asynccontextmanager\n"
            "    async def _lifespan(self, app):\n"
            "        yield\n"
            "\n"
            "    async def __call__(self, scope, receive, send):\n"
            '        await send({"type": "http.response.start", "status": 200, "headers": []})\n'
            '        await send({"type": "http.response.body", "body": b"{}"})\n'
            "\n"
            "\n"
            "class MCPServer:\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        pass\n"
            "\n"
            "    def tool(self, **kwargs):\n"
            "        def decorate(function):\n"
            "            return function\n"
            "        return decorate\n"
            "\n"
            "    def streamable_http_app(self, **kwargs):\n"
            "        return _Transport()\n"
        )
        return package.parent

    def test_server_startup_reason_is_the_last_log_line(self):
        bad = "x" * 32 + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_site = self._write_fake_mcp_package(tmp_path)
            program = (
                "import runpy, sys; "
                "runpy.run_path(sys.argv[1], run_name='server_probe')"
            )
            base_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("L3_")
                and k
                not in (
                    "PYTHONPATH",
                    "LANGFUSE_PUBLIC_KEY",
                    "LF_PUBLIC",
                    "LLMOPS_ENV_FILE",
                )
            }
            env = {
                **base_env,
                "PYTHONPATH": os.pathsep.join(
                    [
                        str(ROOT / "control-plane/tasks"),
                        str(ROOT / "trust-engine"),
                        str(fake_site),
                    ]
                ),
                "L3_DB": str(tmp_path / "server.sqlite"),
                "L3_ADMIN": bad,
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    program,
                    str(ROOT / "control-plane/tasks/server.py"),
                ],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertNotEqual(result.returncode, 0)
            lines = [
                line for line in result.stderr.splitlines() if line.strip()
            ]
            self.assertTrue(lines)
            self.assertIn(self.ADMIN_RULE_MESSAGE, lines[-1])
            self.assertNotIn("Traceback", result.stdout)
            self.assertNotIn(bad, result.stdout + result.stderr)
            self.assertNotIn("x" * 32, result.stdout + result.stderr)

    def test_console_readme_link_and_upgrade_docs(self):
        tasks_readme = (ROOT / "control-plane/tasks/README.md").read_text()
        console_readme = (
            ROOT / "control-plane/console/README.md"
        ).read_text()
        self.assertIn("### 应急撤销和停用", tasks_readme)
        self.assertIn(
            "[本地服务说明](../tasks/README.md#应急撤销和停用)",
            console_readme,
        )
        self.assertNotIn(
            "#退出残留检查数据卷锁与应急撤销", console_readme
        )
        for text in (tasks_readme, console_readme):
            self.assertIn("32 个可见 ASCII 字符", text)
            self.assertIn("0x21", text)
            self.assertIn("先在旧版本用合规", text)
            self.assertIn("已经起不来时", text)
            self.assertIn("日志最后一行", text)
            self.assertIn("l3-status 只显示末 3 行", text)
            self.assertIn(
                "已有租户、用户凭据和任务不受影响", text
            )
        self.assertIn("退出码 2", tasks_readme)
        self.assertIn("422", tasks_readme)
        self.assertIn("不回显", tasks_readme)

    def test_linked_network_must_be_internal(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log = self._fake_docker(tmp_path, internal="false")
            project = "l3verify" + secrets.token_hex(3)
            env = dict(
                os.environ,
                PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
                DOCKER_FAKE_LOG=str(log),
                L3_ADMIN=secrets.token_urlsafe(32),
                L3_VOLUME="l3-unit-" + secrets.token_hex(3),
                L3_PORT="18093",
                L3_REGISTRY_PROJECT=project,
                L3_REGISTRY_DSN="postgresql://l3_reader:test@postgres:5432/litellm",
            )
            result = subprocess.run(
                ["sh", str(root / "control-plane/tasks/run.sh"), "l3-serve"],
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("internal", (result.stderr + result.stdout).lower())
            lines = log.read_text().splitlines()
            self.assertTrue(
                any(
                    "network inspect" in line and f"{project}_l3-link" in line
                    for line in lines
                )
            )
            self.assertFalse(
                any(
                    " up -d" in line
                    for line in lines
                )
            )
            self.assertFalse(any(line.startswith("network create") for line in lines))

    def _valid_langfuse_env(self, tmp_path, project):
        return {
            "LLMOPS_ENV_FILE": str(tmp_path / ".env"),
            "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
            "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            "L3_MCP_KEY": secrets.token_urlsafe(32),
            "L3_REGISTRY_PROJECT": project,
            "L3_REGISTRY_DSN": "postgresql://l3_reader:test@postgres:5432/litellm",
        }

    def test_langfuse_invalid_keys_fail_before_any_docker_command(self):
        cases = [
            ({"L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC"}, "L3_LF_SECRET_KEY"),
            ({"L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC"}, "L3_LF_PUBLIC_KEY"),
            (
                {
                    "L3_LF_PUBLIC_KEY": "",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
                    "L3_LF_SECRET_KEY": "",
                },
                "L3_LF_SECRET_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC value",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC\tvalue",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC\n",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "sk-lf-SYNTHETIC",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC!",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
                    "L3_LF_SECRET_KEY": "pk-lf-SYNTHETIC",
                },
                "L3_LF_SECRET_KEY",
            ),
            (
                {
                    "L3_LF_PUBLIC_KEY": "pk-lf-\u00e9",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
                "L3_LF_PUBLIC_KEY",
            ),
        ]
        script = self._normal_fake_docker()
        for shell in self._shells():
            for env_extra, expected in cases:
                with self.subTest(shell=shell, env=sorted(env_extra)):
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_path = Path(tmp)
                        result, lines, _ = self._run_l3_serve(
                            tmp_path,
                            script,
                            env_extra=env_extra,
                            shell=shell,
                        )
                        output = result.stderr + result.stdout
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(expected, output)
                        self.assertNotIn("SYNTHETIC", output)
                        self.assertEqual(lines, [])

    def test_langfuse_gateway_public_key_match_differs_or_missing(self):
        ports = [fake_l3_entry(self), fake_l3_entry(self)]
        script = self._normal_fake_docker(
            'case "$*" in\n'
            '  "ps "*service=edge*) echo edge-id ;;\n'
            f'  "inspect "*HostPort*) echo "{ports[0]} {ports[1]}" ;;\n'
            "esac\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            project = "l3verify" + secrets.token_hex(3)
            base_env = self._valid_langfuse_env(tmp_path, project)
            base_env.update(L3_PORT=str(ports[0]), L3_CONTROL_PORT=str(ports[1]))
            secrets_path = Path(str(tmp_path / ".env") + ".langfuse")
            secrets_path.write_text(
                "LF_PUBLIC=SYNTHETICGATEWAY\nLF_SECRET=SYNTHETICGATEWAYSECRET\n"
            )
            env_same = dict(
                base_env, L3_LF_PUBLIC_KEY="pk-lf-SYNTHETICGATEWAY"
            )
            result, lines, _ = self._run_l3_serve(
                tmp_path, script, env_extra=env_same
            )
            output = result.stderr + result.stdout
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("separate Langfuse project", output)
            self.assertNotIn("SYNTHETICGATEWAY", output)
            self.assertNotIn("SYNTHETICGATEWAYSECRET", output)
            self.assertEqual(lines, [])
            secrets_path.write_text(
                "LANGFUSE_PUBLIC_KEY=pk-lf-SYNTHETICGATEWAY\n"
            )
            result, lines, _ = self._run_l3_serve(
                tmp_path, script, env_extra=env_same
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("separate Langfuse project", result.stderr + result.stdout)
            self.assertEqual(lines, [])
            secrets_path.write_text("LF_PUBLIC=DIFFERENTGATEWAY\n")
            result, lines, _ = self._run_l3_serve(
                tmp_path, script, env_extra=env_same
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(
                any("compose.langfuse.yaml up -d" in line for line in lines)
            )
            secrets_path.unlink()
            result, lines, _ = self._run_l3_serve(
                tmp_path, script, env_extra=env_same
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("gateway public key is unavailable", result.stderr)

    def test_langfuse_lf_link_must_be_internal(self):
        script = (
            "#!/bin/sh\n"
            + FAKE_DOCKER_LOG_SNIPPET
            + FAKE_DOCKER_CIDFILE_SNIPPET
            + 'case " $* " in\n'
            '  *" inspect -f {{.Internal}} "*"_lf-link"*) echo false ;;\n'
            '  *" inspect -f {{.Internal}} "*) echo true ;;\n'
            "esac\n"
            "exit 0\n"
        )
        for shell in self._shells():
            with self.subTest(shell=shell):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    project = "l3verify" + secrets.token_hex(3)
                    result, lines, _ = self._run_l3_serve(
                        tmp_path,
                        script,
                        env_extra=self._valid_langfuse_env(tmp_path, project),
                        shell=shell,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("internal", (result.stderr + result.stdout).lower())
                    self.assertTrue(
                        any(
                            "network inspect -f {{.Internal}} "
                            in line
                            and f"{project}_lf-link" in line
                            for line in lines
                        )
                    )
                    self.assertFalse(
                        any(line.startswith("network create") for line in lines)
                    )
                    self.assertFalse(
                        any(
                            "/tasks/server.py" in line
                            or "port_forward.py" in line
                            or "langfuse_proxy.py" in line
                            for line in lines
                        )
                    )

    def test_l3_langfuse_check_validates_keys_before_docker(self):
        script = (
            "#!/bin/sh\n"
            + FAKE_DOCKER_LOG_SNIPPET
            + "exit 0\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            docker = tmp_path / "docker"
            docker.write_text(script)
            docker.chmod(0o755)
            log = tmp_path / "docker.log"
            env = {
                key: value
                for key, value in os.environ.items()
                if key
                not in (
                    "L3_LF_PUBLIC_KEY",
                    "L3_LF_SECRET_KEY",
                    "L3_REGISTRY_PROJECT",
                    "LANGFUSE_PUBLIC_KEY",
                    "LF_PUBLIC",
                    "LLMOPS_ENV_FILE",
                )
            }
            env.update(
                PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
                DOCKER_FAKE_LOG=str(log),
                L3_REGISTRY_PROJECT="l3verify" + secrets.token_hex(2),
                LLMOPS_ENV_FILE=str(tmp_path / ".env"),
            )
            invalid = dict(
                env,
                L3_LF_PUBLIC_KEY="pk-lf-SYNTHETIC",
                L3_LF_SECRET_KEY="sk-lf-SYNTHETIC!",
            )
            result = subprocess.run(
                ["sh", str(ROOT / "control-plane/tasks/run.sh"), "l3-langfuse-check"],
                env=invalid,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("L3_LF_SECRET_KEY", result.stderr + result.stdout)
            self.assertFalse(log.exists() and log.read_text().strip())
            missing = dict(env)
            result = subprocess.run(
                ["sh", str(ROOT / "control-plane/tasks/run.sh"), "l3-langfuse-check"],
                env=missing,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("L3_LF_PUBLIC_KEY", result.stderr + result.stdout)
            self.assertFalse(log.exists() and log.read_text().strip())
            valid = dict(
                env,
                L3_LF_PUBLIC_KEY="pk-lf-SYNTHETIC",
                L3_LF_SECRET_KEY="sk-lf-SYNTHETIC",
            )
            result = subprocess.run(
                ["sh", str(ROOT / "control-plane/tasks/run.sh"), "l3-langfuse-check"],
                env=valid,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            command = log.read_text()
            self.assertIn("network l3verify", command)
            self.assertIn("_lf-link", command)
            self.assertIn("-e L3_LF_PUBLIC_KEY", command)


    def test_readme_emergency_examples_do_not_embed_credentials_in_commands(self):
        readme = (ROOT / "control-plane/tasks/README.md").read_text()
        self.assertNotIn("printf '%s' '{\"op\":\"revoke\"", readme)
        self.assertNotIn("printf '%s' '{\"op\":\"disable\"", readme)
        self.assertIn("stty -echo", readme)
        self.assertIn("L3_CREDENTIAL", readme)
        self.assertIn("unset L3_CREDENTIAL", readme)
        self.assertIn("L3_ADMIN", readme)
        self.assertIn("L3_MCP_KEY", readme)
        self.assertIn("600", readme)
        in_code = False
        code_lines = []
        for line in readme.splitlines():
            if line.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                code_lines.append(line)
        emergency_commands = [
            line
            for line in code_lines
            if "emergency_control.py" in line and "docker exec" in line
        ]
        self.assertTrue(emergency_commands)
        for line in emergency_commands:
            self.assertNotIn("token", line)
            self.assertNotIn("L3_ADMIN", line)
            self.assertNotIn("L3_CREDENTIAL", line)
        deploy_readme = (ROOT / "deploy/compose/README.md").read_text()
        self.assertNotIn("Bearer <MASTER_KEY>", deploy_readme)

    def test_fake_docker_log_append_is_atomic_for_long_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log = tmp_path / "docker.log"
            fake = tmp_path / "fake-docker"
            fake.write_text("#!/bin/sh\n" + FAKE_DOCKER_LOG_SNIPPET)
            fake.chmod(0o755)
            env = dict(os.environ, DOCKER_FAKE_LOG=str(log))
            long_payload = "A" * 1300 + "END"

            def invoke(index):
                return subprocess.run(
                    [str(fake), "run", f"marker-{index}", long_payload],
                    env=env,
                    capture_output=True,
                    text=True,
                )

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(invoke, range(120)))
            self.assertTrue(all(result.returncode == 0 for result in results))
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 120)
            pattern = re.compile(
                r"^run marker-\d+ " + re.escape("A" * 1300 + "END") + r"$"
            )
            for line in lines:
                self.assertRegex(line, pattern)


class LangfuseConfigTests(unittest.TestCase):
    def _valid(self):
        return {
            "L3_LF_PUBLIC_KEY": "pk-lf-Abc_123-xyz",
            "L3_LF_SECRET_KEY": "sk-lf-XYZ_987-abc",
        }

    def test_key_validation_rules_and_no_secret_in_errors(self):
        self.assertEqual(
            langfuse_config_module.load_config(self._valid()),
            ("pk-lf-Abc_123-xyz", "sk-lf-XYZ_987-abc"),
        )
        self.assertIsNone(langfuse_config_module.load_config({}))
        invalid = [
            {"L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC"},
            {"L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC"},
            {"L3_LF_PUBLIC_KEY": "", "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC"},
            {"L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC", "L3_LF_SECRET_KEY": ""},
            {"L3_LF_PUBLIC_KEY": "", "L3_LF_SECRET_KEY": ""},
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC space",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC\ttab",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC\n",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC\r",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC\n",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC\x01",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "sk-lf-SYNTHETIC",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
                "L3_LF_SECRET_KEY": "pk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC!",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC/\u00e9",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
            },
        ]
        for env in invalid:
            with self.subTest(env=env):
                with self.assertRaises(
                    langfuse_config_module.LangfuseConfigError
                ) as caught:
                    langfuse_config_module.load_config(env)
                self.assertNotIn("SYNTHETIC", str(caught.exception))

    def test_gateway_public_key_parsing_and_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / ".env"
            secrets_path = Path(str(base) + ".langfuse")
            env = {"LLMOPS_ENV_FILE": str(base)}
            self.assertFalse(
                langfuse_config_module.verify_separate_project("pk-lf-SYNTHETIC", env)
            )
            secrets_path.write_text(
                "LF_PUBLIC=SYNTHETICGATEWAY\nLF_SECRET=SYNTHETICGATEWAYSECRET\n"
            )
            self.assertEqual(
                langfuse_config_module.gateway_public_key(env),
                "pk-lf-SYNTHETICGATEWAY",
            )
            with self.assertRaises(
                langfuse_config_module.LangfuseConfigError
            ) as caught:
                langfuse_config_module.verify_separate_project(
                    "pk-lf-SYNTHETICGATEWAY", env
                )
            self.assertNotIn("SYNTHETICGATEWAY", str(caught.exception))
            self.assertTrue(
                langfuse_config_module.verify_separate_project(
                    "pk-lf-SYNTHETICOTHER", env
                )
            )
            secrets_path.write_text(
                "LANGFUSE_PUBLIC_KEY=pk-lf-SYNTHETICPUBLIC\n"
            )
            self.assertEqual(
                langfuse_config_module.gateway_public_key(env),
                "pk-lf-SYNTHETICPUBLIC",
            )
            self.assertEqual(
                langfuse_config_module.gateway_public_key(
                    {"LANGFUSE_PUBLIC_KEY": "pk-lf-SYNTHETICENV"}
                ),
                "pk-lf-SYNTHETICENV",
            )
            self.assertIsNone(
                langfuse_config_module.gateway_public_key(
                    {"LANGFUSE_PUBLIC_KEY": "", "LF_PUBLIC": "  "}
                )
            )

    def test_config_cli_fake_environment(self):
        script = ROOT / "control-plane/tasks/langfuse_config.py"
        base = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "L3_LF_PUBLIC_KEY",
                "L3_LF_SECRET_KEY",
                "LANGFUSE_PUBLIC_KEY",
                "LF_PUBLIC",
                "LLMOPS_ENV_FILE",
            )
        }
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / ".env"
            secrets_path = Path(str(base_path) + ".langfuse")
            env = dict(base, LLMOPS_ENV_FILE=str(base_path))
            result = subprocess.run(
                [sys.executable, str(script)],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run(
                [sys.executable, str(script), "--require-enabled"],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            result = subprocess.run(
                [sys.executable, str(script), "--gateway"],
                env=dict(env, L3_LF_PUBLIC_KEY="pk-lf-SYNTHETIC"),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            secrets_path.write_text("LF_PUBLIC=SYNTHETIC\n")
            enabled = dict(
                env,
                L3_LF_PUBLIC_KEY="pk-lf-SYNTHETIC",
                L3_LF_SECRET_KEY="sk-lf-SYNTHETIC",
            )
            result = subprocess.run(
                [sys.executable, str(script), "--gateway"],
                env=enabled,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("separate Langfuse project", result.stderr)
            self.assertNotIn("SYNTHETIC", result.stderr + result.stdout)
            secrets_path.write_text("LF_PUBLIC=OTHER\n")
            result = subprocess.run(
                [sys.executable, str(script), "--gateway"],
                env=enabled,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            secrets_path.unlink()
            result = subprocess.run(
                [sys.executable, str(script), "--gateway"],
                env=enabled,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("gateway public key is unavailable", result.stderr)

    def test_server_rejects_invalid_langfuse_settings(self):
        invalid = [
            {
                "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
                "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC value",
            },
            {"L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC"},
            {"L3_LF_PUBLIC_KEY": "", "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC"},
        ]
        for extra_env in invalid:
            with self.subTest(extra_env=extra_env):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(
                        langfuse_config_module.LangfuseConfigError
                    ):
                        load_server_module(Path(tmp), extra_env=extra_env)
        with tempfile.TemporaryDirectory() as tmp:
            load_server_module(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            load_server_module(
                Path(tmp),
                extra_env={
                    "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
                    "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
                },
            )


class TelemetryTests(unittest.TestCase):
    def _valid_env(self):
        return {
            "L3_LF_PUBLIC_KEY": "pk-lf-SYNTHETIC",
            "L3_LF_SECRET_KEY": "sk-lf-SYNTHETIC",
        }

    def _run_export(self, response=None, error=None, sleep=0):
        calls = []

        class Response:
            def __init__(self):
                self.content = getattr(response, "content", b"{}")
                self.status_code = getattr(response, "status_code", 200)

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise telemetry_module.httpx.HTTPError("synthetic status")

            async def aiter_raw(self):
                if isinstance(self.content, Exception):
                    raise self.content
                for chunk in (
                    [self.content] if isinstance(self.content, bytes) else self.content
                ):
                    yield chunk

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            @contextlib.asynccontextmanager
            async def stream(self, method, url, auth=None, json=None, headers=None):
                calls.append({"url": url, "auth": auth, "json": json})
                if error is not None:
                    raise error
                if sleep:
                    await asyncio.sleep(sleep)
                yield Response()

        return calls, Client

    def test_hardcoded_url_disabled_and_response_states(self):
        self.assertEqual(
            telemetry_module.LANGFUSE_OTLP_URL,
            "http://langfuse:3000/api/public/otel/v1/traces",
        )
        with patch.dict(os.environ):
            os.environ.pop("L3_LF_PUBLIC_KEY", None)
            os.environ.pop("L3_LF_SECRET_KEY", None)
            self.assertEqual(
                asyncio.run(telemetry_module.export_call("a" * 32, 1, 2, True)),
                "disabled",
            )
        calls, client = self._run_export()
        with patch.dict(os.environ, self._valid_env()), patch.object(
            telemetry_module.httpx, "AsyncClient", lambda **kwargs: client()
        ):
            result = asyncio.run(
                telemetry_module.export_call("a" * 32, 10, 20, True)
            )
        self.assertEqual(result, "accepted")
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0]["url"], "http://langfuse:3000/api/public/otel/v1/traces"
        )
        self.assertEqual(
            calls[0]["auth"], ("pk-lf-SYNTHETIC", "sk-lf-SYNTHETIC")
        )
        self.assertEqual(
            calls[0]["json"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0][
                "status"
            ],
            {"code": 1},
        )
        rejected = type(
            "R", (), {"content": b'{"partialSuccess":{"rejectedSpans":1}}'}
        )
        calls, client = self._run_export(response=rejected)
        with patch.dict(os.environ, self._valid_env()), patch.object(
            telemetry_module.httpx, "AsyncClient", lambda **kwargs: client()
        ):
            self.assertEqual(
                asyncio.run(
                    telemetry_module.export_call("a" * 32, 1, 2, False)
                ),
                "rejected",
            )
        for kwargs in (
            {"error": telemetry_module.httpx.ConnectError("synthetic connect")},
            {"response": type("R", (), {"status_code": 500})},
            {
                "response": type(
                    "R",
                    (),
                    {"content": ValueError("synthetic json")},
                )
            },
        ):
            with self.subTest(kwargs=kwargs):
                calls, client = self._run_export(**kwargs)
                with patch.dict(os.environ, self._valid_env()), patch.object(
                    telemetry_module.httpx, "AsyncClient", lambda **kw: client()
                ):
                    self.assertEqual(
                        asyncio.run(
                            telemetry_module.export_call(
                                "a" * 32, 1, 2, True
                            )
                        ),
                        "failed",
                    )

    def test_oversized_response_is_dropped_without_reading_it_all(self):
        read = []

        def endless():
            while True:
                read.append(1)
                yield b"x" * 16384

        response = type("R", (), {"content": endless()})
        _, client = self._run_export(response=response)
        with patch.dict(os.environ, self._valid_env()), patch.object(
            telemetry_module.httpx, "AsyncClient", lambda **kwargs: client()
        ):
            self.assertEqual(
                asyncio.run(telemetry_module.export_call("a" * 32, 1, 2, True)),
                "failed",
            )
        self.assertEqual(len(read), 5)

    def test_total_timeout_bounds_export_and_does_not_swallow_cancel(self):
        calls, client = self._run_export(sleep=1.0)
        with patch.dict(os.environ, self._valid_env()), patch.object(
            telemetry_module, "EXPORT_TOTAL_TIMEOUT_SECONDS", 0.05
        ), patch.object(
            telemetry_module.httpx, "AsyncClient", lambda **kwargs: client()
        ):
            started = time.monotonic()
            result = asyncio.run(
                telemetry_module.export_call("a" * 32, 1, 2, True)
            )
            elapsed = time.monotonic() - started
        self.assertEqual(result, "failed")
        self.assertLess(elapsed, 0.5)

        async def scenario():
            _, slow_client = self._run_export(sleep=1.0)
            with patch.dict(
                os.environ, self._valid_env()
            ), patch.object(
                telemetry_module.httpx,
                "AsyncClient",
                lambda **kwargs: slow_client(),
            ):
                task = asyncio.create_task(
                    telemetry_module.export_call("a" * 32, 1, 2, True)
                )
                await asyncio.sleep(0.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(scenario())

    def test_business_result_survives_export_timeout_and_failure(self):
        class FakeStore:
            def __init__(self):
                self.finished = []
                self.exports = []

            def run(self, *args, **kwargs):
                return {
                    "outcome": "allowed",
                    "call_id": "b" * 32,
                    "payload": {
                        "server_id": "clock-id",
                        "name": "utc_time",
                        "arguments": {},
                    },
                }

            def finish_call(self, call_id, success, elapsed=None):
                self.finished.append((call_id, success, elapsed))

            def report_export(self, call_id, status):
                self.exports.append((call_id, status))

        class Response:
            def __init__(self, payload):
                self.content = payload
                self.status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return json.loads(self.content)

            async def aiter_raw(self):
                yield self.content

        def run_case(mode):
            calls = []

            class Client:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

                async def post(self, url, headers=None, json=None, auth=None):
                    calls.append(str(url))
                    if "/mcp-rest/tools/call" in str(url):
                        if mode == "downstream_error":
                            raise telemetry_module.httpx.ConnectError(
                                "synthetic downstream"
                            )
                        return Response(
                            b'{"isError":false,"content":[{"type":"text","text":"ok"}]}'
                        )
                    if mode == "export_timeout":
                        await asyncio.sleep(1.0)
                    if mode == "export_error":
                        raise telemetry_module.httpx.ConnectError(
                            "synthetic export"
                        )
                    return Response(b"{}")

                @contextlib.asynccontextmanager
                async def stream(self, method, url, **kwargs):
                    yield await self.post(url)

            store = FakeStore()
            env = dict(
                self._valid_env(), L3_MCP_KEY="synthetic-mcp-key"
            )
            started = time.monotonic()
            with patch.dict(os.environ, env), patch.object(
                telemetry_module, "EXPORT_TOTAL_TIMEOUT_SECONDS", 0.05
            ), patch.object(
                telemetry_module.httpx, "AsyncClient", lambda **kwargs: Client()
            ):
                result = asyncio.run(
                    mcp_gateway_module.invoke(
                        store, "token", "c" * 32, "clock", {}
                    )
                )
            elapsed = time.monotonic() - started
            return result, store, calls, elapsed

        result, store, calls, elapsed = run_case("export_timeout")
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["call_id"], "b" * 32)
        self.assertEqual(store.exports, [("b" * 32, "failed")])
        self.assertEqual(store.finished[0][1], True)
        self.assertLess(elapsed, 0.5)

        result, store, calls, _ = run_case("export_error")
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(store.exports, [("b" * 32, "failed")])

        result, store, calls, _ = run_case("downstream_error")
        self.assertEqual(
            result,
            {
                "outcome": "failed",
                "reason": "gateway_error",
                "call_id": "b" * 32,
            },
        )
        self.assertEqual(store.exports, [("b" * 32, "accepted")])
        self.assertTrue(
            any("/mcp-rest/tools/call" in url for url in calls)
        )
        self.assertTrue(
            any("langfuse" in url for url in calls)
        )


class Week1IsolatedScriptTests(unittest.TestCase):
    """scripts/week1/week1-isolated.sh and the real run.sh with a fake Docker CLI.

    The flow on real containers is Week1Tests in test_l3_stack.py.
    """

    FAKE_DOCKER = r'''#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_LOG"
[ -z "${FAKE_FAIL:-}" ] || case "$1" in $FAKE_FAIL) echo "injected failure" >&2; exit 1 ;; esac
case "$*" in
    "ps "*sovereignai.l3.managed\"*) [ -z "${FAKE_OBJECTS:-}" ] || printf '%s\n' "$FAKE_OBJECTS" ;;
    "ps "*service=edge*) echo edge-id ;;
    "inspect "*HostPort*) echo "$FAKE_PORTS" ;;
    "volume inspect "*) echo "${FAKE_VOLUME_PROJECT:-}" ;;
esac
'''

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        docker = self.tmp / "docker"
        docker.write_text(self.FAKE_DOCKER)
        docker.chmod(0o755)
        self.log = self.tmp / "docker.log"
        self.project = "sovereignai-week1-" + secrets.token_hex(3)
        ports = [fake_l3_entry(self), fake_l3_entry(self)]
        self.env = {
            "PATH": f"{self.tmp}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "LLMOPS_ENV_FILE": str(self.tmp / ".env"),
            "FAKE_LOG": str(self.log),
            "FAKE_PORTS": f"{ports[0]} {ports[1]}",
            "WEEK1_PROJECT": self.project,
            "WEEK1_PORT": str(ports[0]),
            "WEEK1_CONTROL_PORT": str(ports[1]),
            "WEEK1_STATE_DIR": str(self.tmp / "state"),
            "L3_ADMIN": secrets.token_urlsafe(32),
        }

    def week1(self, *args, **env):
        self.log.write_text("")
        result = subprocess.run(
            ["sh", str(ROOT / "scripts/week1/week1-isolated.sh"), *args],
            env={**self.env, **env},
            text=True,
            capture_output=True,
            timeout=30,
        )
        result.output = result.stdout + result.stderr
        return result

    def changes(self):
        """Docker calls that start, stop or remove something."""
        return [
            line
            for line in self.log.read_text().splitlines()
            if re.match(r"(compose .* (up|down)|run|stop|kill|rm|volume (create|rm)|network (create|rm))\b", line)
        ]

    def test_up_and_down_go_through_the_labeled_compose_project(self):
        result = self.week1("up", L3_REGISTRY_DSN="leaked", L3_LF_PUBLIC_KEY="leaked")
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("READY ", result.stdout)
        up = [line for line in self.changes() if " up " in line]
        self.assertEqual(len(up), 1)
        self.assertIn(f"-p {self.project} ", up[0])
        self.assertNotIn("linked", up[0])
        self.assertNotIn(self.env["L3_ADMIN"], self.log.read_text() + result.output)
        result = self.week1("down")
        self.assertEqual(result.returncode, 0, result.output)
        self.assertEqual(self.changes(), [f"compose -p {self.project} down"])

    def test_docker_query_failure_is_never_reported_as_success(self):
        for mode in ("preflight", "up", "status", "down"):
            with self.subTest(mode):
                result = self.week1(mode, FAKE_FAIL="ps")
                self.assertNotEqual(result.returncode, 0, result.output)
                self.assertFalse(
                    [line for line in self.changes() if not line.startswith("volume create")]
                )

    def test_foreign_objects_in_the_project_are_never_touched(self):
        volume = self.project + "-l3"
        for name, objects in {
            "not L3": f"{self.project}-l3-1||",
            "other volume": f"{self.project}-l3-1|true|other-volume",
            "one of two": f"{self.project}-l3-1|true|{volume}\n{self.project}-db-1||",
        }.items():
            for mode in ("up", "status", "down"):
                with self.subTest(name, mode=mode):
                    result = self.week1(mode, FAKE_OBJECTS=objects)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("nothing was changed", result.output)
                    self.assertEqual(self.changes(), [])

    def test_volume_of_another_project_is_refused(self):
        for mode in ("preflight", "up", "status", "down"):
            with self.subTest(mode):
                result = self.week1(mode, FAKE_VOLUME_PROJECT="sovereignai-week1-other")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("belongs to project sovereignai-week1-other", result.output)
                self.assertEqual(self.changes(), [])

    def test_bad_settings_are_rejected_before_docker(self):
        for name, value, message in (
            ("WEEK1_VOLUME", "sovereignai-l3", "WEEK1_VOLUME must start with"),
            ("WEEK1_PROJECT", "sovereignai-opc", "WEEK1_PROJECT must match"),
            ("WEEK1_PORT", "80", "between 1024 and 65535"),
            ("WEEK1_PORT", "8093-8095", "must be a port"),
            ("WEEK1_NETWORK", "bridge", "not supported any more"),
            ("L3_NAME", "x", "not supported any more"),
            ("L3_NETWORK", "bridge", "not supported any more"),
            ("L3_ADMIN", "", "visible ASCII"),
            ("L3_ADMIN", "x" * 31, "visible ASCII"),
            ("L3_ADMIN", "中" * 32, "visible ASCII"),
            ("L3_ADMIN", "x" * 32 + "\n", "visible ASCII"),
            ("L3_ADMIN", " " + "x" * 32, "visible ASCII"),
        ):
            with self.subTest(name, value=value):
                result = self.week1("up", **{name: value})
                self.assertEqual(result.returncode, 2, result.output)
                self.assertIn(message, result.output)
                self.assertEqual(self.log.read_text(), "")

    def test_preflight_rejects_non_visible_ascii_admin(self):
        for value in ("x" * 31, "中" * 32, "x" * 32 + "\n", " " + "x" * 32, "x" * 16 + " " + "x" * 16):
            with self.subTest(value=value):
                result = self.week1("preflight", L3_ADMIN=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("visible ASCII", result.output)
                self.assertNotIn(value, result.output)
                self.assertEqual(self.changes(), [])

    def test_flow_check_rejects_non_visible_ascii_admin(self):
        for value in ("", "x" * 31, "中" * 32, "x" * 32 + "\n", " " + "x" * 32, "x" * 16 + " " + "x" * 16, "x" * 32 + " "):
            with self.subTest(value=value):
                env = dict(os.environ)
                env["L3_ADMIN"] = value
                result = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts/week1/l3_flow_check.py"),
                        "--base-url",
                        "http://127.0.0.1:1",
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("visible ASCII", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                if value:
                    self.assertNotIn(value, result.stdout + result.stderr)

    def test_state_dir_security_rejects_symlinks_unsafe_dirs_and_files(self):
        victim = self.tmp / "victim"
        victim.mkdir()
        victim.chmod(0o755)
        log = victim / "l3-serve.log"
        log.write_text("precious\n")
        log.chmod(0o644)
        link = self.tmp / "state-link"
        link.symlink_to(victim)
        for mode in ("up", "status", "down"):
            result = self.week1(mode, WEEK1_STATE_DIR=str(link))
            self.assertNotEqual(result.returncode, 0, mode)
            self.assertIn("symbolic link", result.output)
            self.assertEqual(log.read_text(), "precious\n")
            self.assertEqual(log.stat().st_mode & 0o777, 0o644)
            self.assertEqual(victim.stat().st_mode & 0o777, 0o755)
        self.assertEqual([p.name for p in victim.iterdir()], ["l3-serve.log"])

        unsafe = self.tmp / "unsafe"
        unsafe.mkdir()
        unsafe.chmod(0o777)
        result = self.week1("up", WEEK1_STATE_DIR=str(unsafe))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("writable by group or others", result.output)
        self.assertEqual(unsafe.stat().st_mode & 0o777, 0o777)

        not_dir = self.tmp / "not-a-dir"
        not_dir.write_text("file\n")
        result = self.week1("status", WEEK1_STATE_DIR=str(not_dir))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a directory", result.output)

        safe = self.tmp / "safe-state"
        result = self.week1("up", WEEK1_STATE_DIR=str(safe))
        self.assertEqual(result.returncode, 0, result.output)
        self.assertEqual(safe.stat().st_mode & 0o777, 0o700)
        self.assertEqual((safe / "l3-serve.log").stat().st_mode & 0o777, 0o600)

        linked_log = self.tmp / "safe-state2"
        linked_log.mkdir(mode=0o700)
        precious = self.tmp / "precious"
        precious.write_text("precious\n")
        (linked_log / "l3-serve.log").symlink_to(precious)
        result = self.week1("up", WEEK1_STATE_DIR=str(linked_log))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(precious.read_text(), "precious\n")


if __name__ == "__main__":
    unittest.main()
