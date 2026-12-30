"""Slow, unauthenticated clients on the host port must not block revoke/disable.

Runs against a real stack: L3 and its edge proxy, started with run.sh in a
disposable project.  L3_TEST_PORT (with L3_ADMIN and optionally
L3_TEST_CONTROL_PORT) targets one that is already running instead.
"""

import http.client
import json
import os
import resource
import secrets
import socket
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from llmops.scripts.images import resolve  # noqa: E402

# The image set under test: SOVEREIGNAI_IMAGES, else the public images.
IMAGES = resolve(Path("/nonexistent"), os.environ)["env"]
PYTHON = IMAGES["LITELLM_PYTHON"]
# In CI a missing Docker must fail these tests, not skip them.
NO_DOCKER = shutil.which("docker") is None and not os.environ.get("CI")
RUN = ROOT / "control-plane/tasks/run.sh"
HOLD_SECONDS = float(os.environ.get("L3_TEST_HOLD_SECONDS", "8"))
HOST_PORT_LIMIT = 1024
PARTIAL_HEAD = b"POST /v1/disable HTTP/1.1\r\nHost: a\r\nX-a: "


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Api:
    def __init__(self, port, admin):
        self.port = port
        self.admin = admin

    def post(self, op, token, body, connection=None, timeout=5):
        """HTTP status and JSON body (or raw text); status 0 when the connection was dropped."""
        conn = connection or http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=timeout
        )
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        try:
            conn.request("POST", "/v1/" + op, json.dumps(body), headers)
            response = conn.getresponse()
            content = response.read()
            try:
                return response.status, json.loads(content or b"null")
            except ValueError:
                return response.status, content[:80].decode("latin-1")
        except (OSError, http.client.HTTPException) as error:
            return 0, type(error).__name__
        finally:
            if connection is None:
                conn.close()

    def ok(self, op, token, **body):
        status, result = self.post(op, token, body, timeout=20)
        if status != 200:
            raise AssertionError(f"{op}: {status} {result}")
        return result

    def tenant(self, agents):
        """A user with one delegated task per agent."""
        tenant = "t" + secrets.token_hex(4)
        user = self.ok("issue", self.admin, tenant=tenant, id="u" + tenant, role="user")
        names = [f"{tenant}-{n}" for n in range(agents)]
        tokens = {
            name: self.ok("issue", self.admin, tenant=tenant, id=name, role="agent")[
                "token"
            ]
            for name in names
        }
        self.ok("ticket", self.admin, tenant=tenant, ticket="c" + tenant, owner="u" + tenant, balance=100)
        self.ok("publish", self.admin, tenant=tenant, ceiling=100, enabled=True)
        tasks = {
            name: self.ok(
                "delegate", user["token"], ticket="c" + tenant, agent=name, ceiling=1, ttl=3600
            )["task"]
            for name in names
        }
        return tenant, user["token"], tokens, tasks


class SlowClients:
    """Hold `target` connections that never finish a request; replace any the
    service closes.  Needs no credential.  Opens at most about 600 connections
    per second: beyond that macOS resets them itself (accept queue of 128) and
    runs out of ephemeral ports, which would test the host, not the service."""

    def __init__(self, port, target, payload=PARTIAL_HEAD):
        self.port = port
        self.payload = payload
        self.target = target
        self.socks = []
        self.opened = 0
        self.peak = 0
        self.stopping = False
        self.threads = [
            threading.Thread(target=self._run, args=(n,), daemon=True) for n in range(4)
        ]
        for thread in self.threads:
            thread.start()

    def _run(self, index):
        mine = []
        share = self.target // len(self.threads)
        while not self.stopping:
            alive = []
            for sock in mine:
                try:
                    if sock.recv(4096) == b"":
                        raise ConnectionError
                    alive.append(sock)
                except BlockingIOError:
                    alive.append(sock)
                except OSError:
                    sock.close()
            mine = alive
            for _ in range(min(3, share - len(mine))):
                try:
                    sock = socket.create_connection(("127.0.0.1", self.port), 2)
                    sock.sendall(self.payload)
                    sock.setblocking(False)
                except OSError:
                    break
                mine.append(sock)
                self.opened += 1
            if index == 0:
                self.peak = max(self.peak, len(mine) * len(self.threads))
            time.sleep(0.02)
        for sock in mine:
            sock.close()

    def stop(self):
        self.stopping = True
        for thread in self.threads:
            thread.join(10)


class Stack:
    """A disposable L3 project; every Docker name starts with its volume name."""

    def __init__(self, volume=None, project=None, admin=None, script=RUN):
        self.script = script
        self.volume = volume or os.environ.get("L3_TEST_PREFIX", "l3-test-") + secrets.token_hex(4)
        self.admin = admin or secrets.token_urlsafe(32)
        self.port, self.control = free_port(), free_port()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("L3_")}
        self.env.update(
            LLMOPS_ENV_FILE="/nonexistent",
            SOVEREIGNAI_IMAGES=IMAGES["SOVEREIGNAI_IMAGE_MODE"],
            L3_ADMIN=self.admin,
            L3_VOLUME=self.volume,
            L3_PROJECT=project or self.volume,
            L3_PORT=str(self.port),
            L3_CONTROL_PORT=str(self.control),
        )

    def run(self, command, **env):
        return subprocess.run(
            ["sh", str(self.script), command], env={**self.env, **env}, capture_output=True, text=True, timeout=150
        )

    def start(self, **env):
        result = self.run("l3-serve", **env)
        if result.returncode:
            raise AssertionError(result.stderr)
        return self

    def remove(self):
        self.run("l3-stop")
        subprocess.run(["docker", "volume", "rm", self.volume], capture_output=True)


@unittest.skipIf(NO_DOCKER, "docker is not installed")
class SlowConnectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 8192:
            resource.setrlimit(resource.RLIMIT_NOFILE, (8192, hard))
        if "L3_TEST_PORT" in os.environ:
            admin, port = os.environ["L3_ADMIN"], int(os.environ["L3_TEST_PORT"])
            control = int(os.environ.get("L3_TEST_CONTROL_PORT", port))
        else:
            stack = Stack()
            cls.addClassCleanup(stack.remove)
            stack.start()
            admin, port, control = stack.admin, stack.port, stack.control
        cls.api = Api(port, admin)
        cls.control = Api(control, admin)

    def hold(self, count, port=None, payload=PARTIAL_HEAD):
        clients = SlowClients(port or self.api.port, count, payload)
        self.addCleanup(clients.stop)
        deadline = time.monotonic() + 10
        while clients.opened < count and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(clients.opened, count)
        return clients

    def check_control(self, count, seconds, control=None, payload=PARTIAL_HEAD):
        """Hold `count` slow connections on every port in use, then revoke/disable."""
        api, control = self.api, control or self.api
        agents = 40
        tenant, user, tokens, tasks = api.tenant(agents)
        clients = [self.hold(count, port, payload) for port in {api.port, control.port}]
        started = time.monotonic()
        results, slowest = [], 0
        for n in range(agents // 2):
            revoked, disabled = f"{tenant}-{2 * n}", f"{tenant}-{2 * n + 1}"
            for call in (
                ("revoke", user, {"task": tasks[revoked]}),
                ("disable", api.admin, {"tenant": tenant, "id": disabled}),
            ):
                begin = time.monotonic()
                results.append(control.post(*call)[0])
                slowest = max(slowest, time.monotonic() - begin)
            time.sleep(max(0, started + (n + 1) * seconds * 2 / agents - time.monotonic()))
        for client in clients:
            client.stop()
        print(
            f"\n{self.id().rsplit('.', 1)[1]}: {results.count(200)}/{agents} ok, slowest {slowest:.2f}s,"
            f" opened {[c.opened for c in clients]}, peak held {[c.peak for c in clients]}"
        )
        self.assertEqual(results, [200] * agents)
        # The effects are real: disabled credentials no longer authenticate.
        self.assertEqual(api.post("queue", tokens[tenant + "-1"], {})[0], 403)

    def test_disable_and_revoke_succeed_while_128_slow_connections_are_held(self):
        self.check_control(128, 3)

    def test_disable_and_revoke_succeed_while_the_host_port_is_kept_full(self):
        self.check_control(HOST_PORT_LIMIT, HOLD_SECONDS)

    def test_control_port_works_while_both_ports_are_flooded(self):
        for name, payload in {
            "partial head": PARTIAL_HEAD,
            "silent": b"",
            "partial body": b"POST /v1/revoke HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer x\r\nContent-Length: 90\r\n\r\n{",
            "refused, then idle": b"POST /v1/revoke HTTP/1.1\r\nHost: a\r\nContent-Length: 0\r\n\r\n",
        }.items():
            with self.subTest(name):
                print("\n" + name, end="")
                self.check_control(HOST_PORT_LIMIT, HOLD_SECONDS, self.control, payload)

    def test_connections_opened_before_a_revocation_carry_no_access(self):
        api = self.api
        tenant, user, tokens, tasks = api.tenant(4)
        names = list(tasks)

        def call(name):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "read_ticket", "arguments": {"task": tasks[name]}},
                }
            ).encode()

        def head(name):
            return (
                f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{api.port}\r\nAuthorization: Bearer {tokens[name]}\r\n"
                "Accept: application/json, text/event-stream\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(call(name))}\r\n\r\n"
            ).encode()

        def answer(sock):
            """Status and tool outcome, or "closed"."""
            try:
                response = http.client.HTTPResponse(sock)
                response.begin()
                body = json.loads(response.read())
            except (OSError, ValueError, http.client.HTTPException):
                return "closed"
            result = body.get("result", {}).get("structuredContent", body)
            return response.status, result.get("outcome") or result.get("detail"), result.get("reason")

        socks = {}
        for name in names:
            socks[name] = socket.create_connection(("127.0.0.1", api.port), 10)
            socks[name].sendall(head(name) + call(name))
            self.assertEqual(answer(socks[name])[:2], (200, "allowed"), name)
        # The last two have sent half a request when access is withdrawn.
        for name in names[2:]:
            socks[name].sendall(head(name) + call(name)[:5])
        time.sleep(0.5)
        for name in names[::2]:
            api.ok("revoke", user, task=tasks[name])
        for name in names[1::2]:
            api.ok("disable", self.api.admin, tenant=tenant, id=name)
        seen = {}
        for name, case in zip(names, ("revoked, idle", "disabled, idle", "revoked, half sent", "disabled, half sent")):
            rest = head(name) + call(name) if "idle" in case else call(name)[5:]
            socks[name].sendall(rest)
            seen[case] = answer(socks[name])
        # The credential of a revoked task is still valid, so its connection
        # stays usable for other requests until the idle timeout closes it.
        idle, begin = socks[names[0]], time.monotonic()
        idle.settimeout(62)
        try:
            closed = idle.recv(1) == b""
        except OSError as error:
            closed = type(error).__name__
        seen["idle connection closed after"] = closed, round(time.monotonic() - begin, 1)
        for sock in socks.values():
            sock.close()
        print("\nafter revocation:", json.dumps(seen))
        for case, result in list(seen.items())[:4]:
            self.assertNotIn("allowed", result, case)

    def test_wrong_credentials_are_still_refused_while_the_port_is_full(self):
        api = self.api
        tenant, _, tokens, _ = api.tenant(1)
        target = {"tenant": tenant, "id": tenant + "-0"}
        expected = [
            api.post("disable", None, target),
            api.post("disable", "wrong", target),
            api.post("disable", tokens[tenant + "-0"], target),
        ]
        self.assertEqual([status for status, _ in expected], [401, 403, 403])
        enabled = api.post("queue", tokens[tenant + "-0"], {})
        self.assertNotEqual(enabled[1], {"detail": "unauthenticated"})
        self.hold(HOST_PORT_LIMIT)
        for _ in range(5):
            self.assertEqual(
                [
                    api.post("disable", None, target),
                    api.post("disable", "wrong", target),
                    api.post("disable", tokens[tenant + "-0"], target),
                ],
                expected,
            )
        # Still enabled: the credential authenticates.
        self.assertEqual(api.post("queue", tokens[tenant + "-0"], {}), enabled)

    def test_150_keep_alive_users_are_all_served(self):
        api = self.api
        tenant, *_ = api.tenant(1)
        barrier = threading.Barrier(150)
        failures, busy = [], []

        def user():
            conn = http.client.HTTPConnection("127.0.0.1", api.port, timeout=30)
            for n in range(4):
                result = api.post("policies", api.admin, {"tenant": tenant}, conn)
                if result == (503, {"detail": "busy_not_applied"}):
                    busy.append(result)
                    time.sleep(1)
                    result = api.post("policies", api.admin, {"tenant": tenant}, timeout=30)
                if result[0] != 200:
                    failures.append(result)
                if n == 0:
                    barrier.wait(30)  # all 150 connections are open at once
                time.sleep(0.5)
            conn.close()

        threads = [threading.Thread(target=user) for _ in range(150)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        print(f"\n600 requests, {len(busy)} answered busy_not_applied and retried once")
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
