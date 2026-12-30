"""The L3 Compose stack and its proxies, tested on real containers.

Every Docker object is created here and carries the L3_TEST_PREFIX prefix.
"""

import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

from test_l3_slow_connections import IMAGES, NO_DOCKER, PYTHON, ROOT, Api, Stack, free_port

PREFIX = os.environ.get("L3_TEST_PREFIX", "l3-test-")
# Prints each request it receives. /drop reads the request and hangs up;
# /v1/disable answers after 4 s. With BIG set, answers 600 MiB in chunks.
UPSTREAM = """
import json, os, sys, time, http.server
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        sys.stdout.write(json.dumps([self.path, [[k.lower(), v] for k, v in self.headers.items()], len(body)]) + "\\n")
        sys.stdout.flush()
        if self.path == "/drop":
            self.close_connection = True
            return
        if self.path == "/v1/disable":
            time.sleep(4)
        self.send_response(200)
        if os.environ.get("BIG"):
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for _ in range(600):
                self.wfile.write(b"100000\\r\\n" + b" " * (1 << 20) + b"\\r\\n")
            self.wfile.write(b"0\\r\\n\\r\\n")
            return
        for name, value in (("Content-Type", "application/json"), ("X-Internal", "1"), ("Content-Length", "2")):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(b"{}")
    def log_message(self, *args): pass
http.server.ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), Handler).serve_forever()
"""
REACH = """
import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close(); print("open")
except OSError: print("closed")
"""


def docker(*args, check=True, input=None):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=90, input=input)
    if check and result.returncode:
        raise AssertionError(result.stderr)
    return (result.stdout + (result.stderr if args[0] == "logs" else "")).strip()


def reach(network, host, port):
    return docker(
        "run", "--rm", "--name", PREFIX + "peer-" + secrets.token_hex(3), "--network", network,
        "--entrypoint", PYTHON, IMAGES["LITELLM_IMAGE"], "-c", REACH, host, str(port),
    )


def raw(port, data):
    with socket.create_connection(("127.0.0.1", port), 15) as sock:
        sock.sendall(data)
        response = http.client.HTTPResponse(sock)
        response.begin()
        return response.status, dict(response.getheaders())


def wait(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.2)


@unittest.skipIf(NO_DOCKER, "docker is not installed")
class ProxyConfigTests(unittest.TestCase):
    """Both HAProxy configurations in front of a recording upstream."""

    def proxy(self, config, alias, upstream_port, listen, env=()):
        name = PREFIX + secrets.token_hex(3)
        docker("network", "create", name)
        self.addCleanup(docker, "network", "rm", name, check=False)
        for suffix in ("-up", "-px"):
            self.addCleanup(docker, "rm", "-f", name + suffix, check=False)
        docker("run", "-d", "--name", name + "-up", "--network", name, "--network-alias", alias,
               "--entrypoint", PYTHON, IMAGES["LITELLM_IMAGE"], "-c", UPSTREAM, str(upstream_port))
        docker("run", "-d", "--name", name + "-px", "--network", name, "-p", f"127.0.0.1::{listen}", *env,
               "-v", f"{ROOT}/control-plane/tasks/{config}:/usr/local/etc/haproxy/haproxy.cfg:ro",
               IMAGES["HAPROXY_IMAGE"])
        port = int(docker("port", name + "-px", str(listen)).splitlines()[0].rsplit(":", 1)[1])
        self.name = name
        return port

    def seen(self):
        return [json.loads(line) for line in docker("logs", self.name + "-up").splitlines()]

    def ready(self, port, request):
        def ok():
            try:
                return raw(port, request)[0] == 200
            except OSError:
                return False
        wait(ok)
        return len(self.seen())

    def test_edge_strips_forged_headers_and_never_resends_a_write(self):
        port = self.proxy("haproxy.cfg", "l3-private", 8000, 8000, ("-p", "127.0.0.1::8001"))
        secret = secrets.token_hex(16)
        def request(path, extra=""):
            return (f"POST {path} HTTP/1.1\r\nHost: h:1\r\nAuthorization: Bearer {secret}\r\n{extra}"
                    "Content-Length: 2\r\n\r\n{}").encode()
        before = self.ready(port, request("/v1/queue"))
        forged = ("X-Forwarded-For: 127.0.0.1\r\nX-Forwarded-Proto: https\r\nX-Forwarded-User: admin\r\n"
                  "Forwarded: for=127.0.0.1\r\nX-Real-IP: 127.0.0.1\r\n")
        self.assertEqual(raw(port, request("/v1/queue", forged))[0], 200)
        headers = dict(self.seen()[before][1])
        self.assertEqual(headers, {"host": "h:1", "authorization": "Bearer " + secret, "content-length": "2",
                                   "connection": "close"})
        self.assertEqual(raw(port, request("/drop"))[0], 502)
        time.sleep(1)
        self.assertEqual(len([r for r in self.seen() if r[0] == "/drop"]), 1)
        self.assertEqual(raw(port, b"POST /v1/revoke HTTP/1.1\r\nHost: h\r\nContent-Length: 5000\r\n\r\n" + b"x" * 5000)[0], 413)
        # A slow answer outlives the client timeout, which is only for clients.
        control = int(docker("port", self.name + "-px", "8001").splitlines()[0].rsplit(":", 1)[1])
        self.assertEqual(raw(control, request("/v1/disable"))[0], 200)
        self.assertEqual(raw(control, request("/v1/queue"))[0], 404)
        self.assertNotIn(secret, docker("logs", self.name + "-px"))

    def test_revokes_on_the_main_entry_cannot_take_the_slots_of_the_separate_one(self):
        port = self.proxy("haproxy.cfg", "l3-private", 8000, 8000, ("-p", "127.0.0.1::8001"))
        control = int(docker("port", self.name + "-px", "8001").splitlines()[0].rsplit(":", 1)[1])
        def request(path, method="POST"):
            return f"{method} {path} HTTP/1.1\r\nHost: h\r\nContent-Length: 2\r\n\r\n{{}}".encode()
        self.ready(port, request("/v1/queue"))
        # Each of these takes the upstream 4 s; the separate entry has 64 slots.
        flood = [threading.Thread(target=raw, args=(port, request("/v1/disable"))) for _ in range(100)]
        for thread in flood:
            thread.start()
        time.sleep(1)
        started = time.monotonic()
        self.assertEqual(raw(control, request("/v1/revoke"))[0], 200)
        self.assertLess(time.monotonic() - started, 0.5)
        for thread in flood:
            thread.join(60)
        seen = len(self.seen())
        for entry in (port, control):
            for method in ("GET", "PUT", "DELETE", "OPTIONS"):
                self.assertEqual(raw(entry, request("/v1/revoke", method))[0], 405, method)
        self.assertEqual(raw(port, request("/console/", "GET"))[0], 413)
        self.assertEqual(len(self.seen()), seen)

    def test_langfuse_proxy_passes_only_the_trace_write(self):
        port = self.proxy("haproxy-langfuse.cfg", "fake-langfuse-1", 3000, 3000, ("-e", "LF_CONTAINER=fake-langfuse-1"))
        path, secret = "/api/public/otel/v1/traces", secrets.token_hex(16)
        def request(target=path, method="POST", length="2", extra="", body="{}"):
            length = f"Content-Length: {length}\r\n" if length else ""
            return (f"{method} {target} HTTP/1.1\r\nHost: evil\r\nAuthorization: Basic {secret}\r\n"
                    f"Content-Type: application/json\r\n{extra}{length}\r\n{body}").encode()
        before = self.ready(port, request())
        status, headers = raw(port, request(extra="Cookie: a=b\r\nX-Other: 1\r\n"))
        self.assertEqual(status, 200)
        self.assertNotIn("x-internal", {name.lower() for name in headers})
        got = self.seen()[before]
        self.assertEqual(got[0], path)
        self.assertEqual(dict(got[1]), {
            "host": "langfuse:3000", "authorization": "Basic " + secret,
            "content-type": "application/json", "content-length": "2", "connection": "close"})
        forwarded = len(self.seen())
        rejected = {
            "GET": (request(method="GET"), 405), "DELETE": (request(method="DELETE"), 405),
            "no length": (request(length="", body=""), 411), "too large": (request(length="1048577", body=""), 413),
            "chunked": (request(length="", extra="Transfer-Encoding: chunked\r\n", body="2\r\n{}\r\n0\r\n\r\n"), 400),
            "two credentials": (request(extra="Authorization: Basic x\r\n"), 400),
            "absolute URI": (request("http://langfuse:3000" + path), 400),
        }
        for target in ("/api/public/observations", path + "/", path + "?a=1", path.upper(), "/api//public/otel/v1/traces",
                       "/api/public/otel/v1/%74races", "/x/.." + path):
            rejected[target] = request(target), 404
        for name, (data, expected) in rejected.items():
            with self.subTest(name):
                self.assertEqual(raw(port, data)[0], expected)
        self.assertEqual(len(self.seen()), forwarded)
        logs = docker("logs", self.name + "-px")
        self.assertIn("langfuse-proxy method=POST status=200", logs)
        self.assertNotIn(secret, logs)


@unittest.skipIf(NO_DOCKER, "docker is not installed")
class StackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = Stack()
        cls.addClassCleanup(cls.stack.remove)
        cls.stack.start()
        cls.api = Api(cls.stack.port, cls.stack.admin)
        cls.tenant = cls.api.tenant(1)[0]

    def container(self, service, stack=None):
        return f"{(stack or self.stack).env['L3_PROJECT']}-{service}-1"

    def data_is_there(self):
        try:
            return self.api.post("console", self.stack.admin, {"tenant": self.tenant})[0] == 200 and bool(
                self.api.ok("console", self.stack.admin, tenant=self.tenant)["tasks"])
        except (OSError, AssertionError):
            return False

    def objects(self):
        label = "label=com.docker.compose.project=" + self.stack.env["L3_PROJECT"]
        return (sorted(docker("ps", "-a", "--filter", label, "--format", "{{.Names}}").split()),
                sorted(docker("network", "ls", "--filter", label, "--format", "{{.Name}}").split()))

    def test_containers_are_hardened_and_only_loopback_is_published(self):
        limits = {"l3": (512, 1.0, 256, 4096), "edge": (128, 0.5, 64, 16384)}
        for service, (memory, cpus, pids, nofile) in limits.items():
            info = json.loads(docker("inspect", self.container(service)))[0]
            host = info["HostConfig"]
            self.assertTrue(host["ReadonlyRootfs"])
            self.assertEqual((host["CapDrop"], host["CapAdd"]), (["ALL"], None))
            self.assertEqual(host["SecurityOpt"], ["no-new-privileges"])
            self.assertFalse(host["Privileged"])
            self.assertEqual((host["Memory"] >> 20, host["NanoCpus"] / 1e9, host["PidsLimit"]), (memory, cpus, pids))
            self.assertEqual([(u["Name"], u["Hard"]) for u in host["Ulimits"]], [("nofile", nofile)])
            self.assertEqual(info["Config"]["User"], {"l3": "65532:65532", "edge": "99:99"}[service])
            self.assertEqual(host["RestartPolicy"]["Name"], "unless-stopped")
            self.assertNotIn("docker.sock", json.dumps(info["Mounts"]))
            self.assertFalse([m for m in info["Mounts"] if m["Type"] == "bind" and m["RW"]])
            bound = [b["HostIp"] for ports in info["NetworkSettings"]["Ports"].values() for b in ports or []]
            self.assertEqual(bound, ["127.0.0.1"] * (2 if service == "edge" else 0))

    def test_l3_cannot_reach_the_internet(self):
        self.assertEqual(docker("exec", self.container("l3"), PYTHON, "-c", REACH, "1.1.1.1", "443"), "closed")

    def test_volume_has_one_owner_across_projects(self):
        other = Stack(self.stack.volume, self.stack.volume + "-b")
        self.addCleanup(other.run, "l3-stop")
        refused = other.run("l3-serve")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"already in use by: {self.container('l3')}", refused.stderr)
        # Without that early check the lock in the volume still refuses.
        env = {**other.env, **IMAGES, "L3_SOURCE": "test",
               "L3_CONSOLE_DIR": str(ROOT / "control-plane/tasks")}
        direct = subprocess.run(
            ["docker", "compose", "--env-file", "/dev/null", "-p", other.env["L3_PROJECT"], "-f",
             str(ROOT / "control-plane/tasks/compose.yaml"), "up", "-d", "--wait", "--wait-timeout", "40"],
            env=env, capture_output=True, text=True, timeout=90)
        self.assertNotEqual(direct.returncode, 0)
        self.assertIn("already locked by another L3 instance", docker("logs", self.container("l3", other)))
        self.assertTrue(self.data_is_there())

    def test_killed_containers_recover_with_data_and_no_leftovers(self):
        before = self.objects()
        for service in ("l3", "edge"):
            with self.subTest(service):
                docker("kill", self.container(service))
                self.assertFalse(self.data_is_there())
                self.stack.start()
                wait(self.data_is_there)
                self.assertEqual(self.objects(), before)
        # A crash (not `docker kill`) restarts the edge without any command.
        docker("exec", self.container("edge"), "sh", "-c", "kill -9 $(pgrep -P 1)")
        wait(self.data_is_there)

    def test_stop_removes_everything_but_the_volume(self):
        stack = Stack().start()
        self.addCleanup(stack.remove)
        label = "label=com.docker.compose.project=" + stack.env["L3_PROJECT"]
        self.assertEqual(stack.run("l3-stop").returncode, 0)
        self.assertEqual(docker("ps", "-aq", "--filter", label) + docker("network", "ls", "-q", "--filter", label), "")
        self.assertEqual(docker("volume", "ls", "-q", "--filter", "name=^" + stack.volume + "$"), stack.volume)

    def ids(self):
        return docker("ps", "-q", "--no-trunc", "--filter", "label=com.docker.compose.project=" + self.stack.env["L3_PROJECT"])

    def test_foreign_project_is_never_started_in_or_stopped(self):
        project = PREFIX + "x-" + secrets.token_hex(3)
        with tempfile.TemporaryDirectory() as tmp:
            compose = os.path.join(tmp, "compose.json")
            with open(compose, "w") as handle:
                json.dump({"services": {"postgres": {"image": IMAGES["HAPROXY_IMAGE"], "command": ["sleep", "600"]}}}, handle)
            base = ("compose", "-p", project, "-f", compose)
            self.addCleanup(docker, "network", "rm", project + "_default", check=False)
            self.addCleanup(docker, "rm", "-f", project + "-postgres-1", check=False)
            docker(*base, "up", "-d")
            before = docker("inspect", "-f", "{{.Id}} {{.State.StartedAt}}", project + "-postgres-1")
            foreign = Stack(volume=project)
            for command in ("l3-stop", "l3-serve"):
                result = foreign.run(command)
                self.assertNotEqual(result.returncode, 0, command)
                self.assertIn("nothing was changed", result.stderr)
            self.assertEqual(docker("inspect", "-f", "{{.Id}} {{.State.StartedAt}}", project + "-postgres-1"), before)

    def test_failed_restart_leaves_the_running_instance_alone(self):
        before = self.ids()
        other = Stack(self.stack.volume + "-other", self.stack.env["L3_PROJECT"])
        self.assertNotEqual(other.run("l3-serve").returncode, 0)
        self.assertNotEqual(other.run("l3-stop").returncode, 0)
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            result = self.stack.run("l3-serve", L3_CONTROL_PORT=str(port))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"port {port} is in use", result.stderr)
        self.assertEqual(self.ids(), before)
        self.assertTrue(self.data_is_there())
        control = Api(self.stack.control, self.stack.admin)
        self.assertEqual(control.post("disable", self.stack.admin, {"tenant": self.tenant, "id": "none"})[0], 403)

    def test_settings_l3_would_refuse_leave_the_running_instance_alone(self):
        before = self.ids()
        self.addCleanup(self.stack.start)
        tenant, user, tokens, tasks = self.api.tenant(1)
        task = next(iter(tasks.values()))
        other_tenant, other_user, _, other_tasks = self.api.tenant(1)
        bad_admins = (
            "short-pass",
            "x" * 31,
            "中" * 32,
            "x" * 32 + "\n",
            " " + "x" * 32,
            "x" * 16 + " " + "x" * 16,
            "x" * 32 + " ",
        )
        cases = [("L3_ADMIN", value) for value in bad_admins] + [
            ("L3_AGENT_CONCURRENCY", "0"),
            ("L3_AGENT_CONCURRENCY", ""),
            ("L3_AGENT_CONCURRENCY", "abc"),
        ]
        for name, value in cases:
            with self.subTest(name=name, value=value):
                result = self.stack.run("l3-serve", **{name: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)
                if name == "L3_ADMIN":
                    self.assertIn("visible ASCII", result.stderr)
                    self.assertNotIn(value, result.stderr + result.stdout)
                self.assertEqual(self.ids(), before)
        self.assertTrue(self.data_is_there())
        control = Api(self.stack.control, self.stack.admin)
        self.assertEqual(control.post("revoke", user, {"task": task})[0], 200)
        agent = next(iter(tokens))
        self.assertEqual(control.post("disable", self.stack.admin, {"tenant": tenant, "id": agent})[0], 200)
        result = self.stack.run("l3-serve", L3_AGENT_CONCURRENCY="8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(docker("exec", self.container("l3"), "printenv", "L3_AGENT_CONCURRENCY"), "8")
        # A compliant new admin credential replaces the old one; existing user
        # credentials and tasks in the volume keep working.
        new_admin = secrets.token_urlsafe(32)
        result = self.stack.run("l3-serve", L3_ADMIN=new_admin)
        self.assertEqual(result.returncode, 0, result.stderr)
        new_api = Api(self.stack.port, new_admin)
        self.assertEqual(new_api.post("console", other_user, {"tenant": other_tenant})[0], 200)
        snapshot = new_api.ok("console", other_user, tenant=other_tenant)
        self.assertTrue(snapshot["tasks"])
        self.assertTrue(other_tasks)

    def test_changed_code_or_proxy_configuration_replaces_the_containers(self):
        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("control-plane/tasks", "trust-engine", "llmops/scripts", "deploy/compose"):
                shutil.copytree(ROOT / folder, os.path.join(tmp, folder), ignore=shutil.ignore_patterns("__pycache__", ".env*"))
            tasks = os.path.join(tmp, "control-plane/tasks")
            stack = Stack(script=os.path.join(tasks, "run.sh"))
            self.addCleanup(Stack(stack.volume).remove)
            stack.start()
            api = Api(stack.port, stack.admin)
            tenant = api.tenant(1)[0]
            started = lambda: [docker("inspect", "-f", "{{.State.StartedAt}}", self.container(s, stack)) for s in ("l3", "edge")]
            first = started()
            stack.start()
            self.assertEqual(started(), first)
            for name, old, new in (("server.py", b'{"outcome":"denied"}', b'{"outcome":"changed"}'),
                                   ("haproxy.cfg", b"deny status 405 if control", b"deny status 410 if control")):
                path = os.path.join(tasks, name)
                with open(path, "rb") as handle:
                    content = handle.read()
                self.assertIn(old, content)
                with open(path, "wb") as handle:
                    handle.write(content.replace(old, new))
            stack.start()
            self.assertFalse(set(started()) & set(first))
            self.assertEqual(api.post("queue", None, {})[1], {"outcome": "changed"})
            self.assertEqual(raw(stack.port, b"GET /v1/revoke HTTP/1.1\r\nHost: h\r\n\r\n")[0], 410)
            self.assertTrue(api.ok("console", stack.admin, tenant=tenant)["tasks"])

    def test_status_reports_a_stopped_container_and_the_emergency_command_works(self):
        user = self.api.tenant(1)
        name, token = next(iter(user[2].items()))
        listing = self.stack.run("l3-status")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        command = [line.strip() for line in listing.stdout.splitlines() if "emergency_control.py" in line]
        self.assertEqual(len(command), 1)
        # The README finds the container by its labels.
        found = docker("ps", "--filter", "label=sovereignai.l3.service=server", "--filter",
                       "label=sovereignai.l3.volume=" + self.stack.volume, "--format", "{{.Names}}")
        self.assertEqual(found, self.container("l3"))
        self.assertIn(f"exec -i {found} ", command[0])
        docker("kill", self.container("edge"))
        broken = self.stack.run("l3-status")
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn(f"docker start {self.container('edge')}", broken.stderr)
        # Both host ports are gone now; the printed command does not need them.
        order = json.dumps({"op": "disable", "token": self.stack.admin, "body": {"tenant": user[0], "id": name}})
        self.assertIn("allowed", docker(*command[0].split()[1:], input=order + "\n"))
        docker("start", self.container("edge"))
        wait(lambda: self.stack.run("l3-status").returncode == 0)
        self.assertEqual(self.api.post("queue", token, {}), (403, {"detail": "unauthenticated"}))

    def test_other_instances_are_named_at_start(self):
        old = "l3-serve-" + secrets.token_hex(6)
        self.addCleanup(docker, "rm", "-f", old, check=False)
        docker("run", "-d", "--name", old, "--network", "none", IMAGES["HAPROXY_IMAGE"], "sleep", "600")
        stderr = self.stack.run("l3-serve").stderr
        self.assertIn(old, stderr)
        self.assertIn("在这里撤销对它们无效", stderr)
        self.assertNotIn(self.container("l3") + "  volume", stderr)

    def test_disable_behind_a_long_read_is_refused_and_can_be_retried(self):
        tenant, _, tokens, _ = self.api.tenant(1)
        (name, token), = tokens.items()
        reader = subprocess.Popen(
            ["docker", "exec", self.container("l3"), PYTHON, "-c",
             "import sqlite3, time; db = sqlite3.connect('/home/nonroot/tasks.sqlite'); db.execute('BEGIN');"
             "db.execute('SELECT * FROM principals').fetchall(); print('held', flush=True); time.sleep(12)"],
            stdout=subprocess.PIPE, text=True)
        self.assertEqual(reader.stdout.readline(), "held\n")
        control = Api(self.stack.control, self.stack.admin)
        target = {"tenant": tenant, "id": name}
        self.assertEqual(control.post("disable", self.stack.admin, target, timeout=30), (503, {"detail": "busy_not_applied"}))
        reader.communicate()
        state = docker("exec", self.container("l3"), PYTHON, "-c",
                       "import sqlite3, sys; print(sqlite3.connect('/home/nonroot/tasks.sqlite').execute("
                       "'SELECT disabled FROM principals WHERE id=?', sys.argv[1:]).fetchone()[0])", name)
        self.assertEqual(state, "0")
        self.assertEqual(control.post("disable", self.stack.admin, target)[0], 200)
        self.assertEqual(self.api.post("queue", token, {}), (403, {"detail": "unauthenticated"}))

    def test_start_is_refused_without_a_volume_or_admin_secret(self):
        for name in ("L3_VOLUME", "L3_ADMIN"):
            result = self.stack.run("l3-serve", **{name: ""})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(name, result.stderr)


@unittest.skipIf(NO_DOCKER, "docker is not installed")
class LinkedStackTests(unittest.TestCase):
    def test_peers_cannot_bypass_the_edge_and_langfuse_is_optional(self):
        registry = PREFIX + "reg-" + secrets.token_hex(3)
        langfuse = registry + "-langfuse-1"
        for network in ("_l3-link", "_lf-link"):
            docker("network", "create", "--internal", registry + network)
            self.addCleanup(docker, "network", "rm", registry + network, check=False)
        docker("run", "-d", "--name", langfuse, "--network", registry + "_lf-link", "--entrypoint", PYTHON,
               IMAGES["LITELLM_IMAGE"], "-c", UPSTREAM, "3000")
        self.addCleanup(docker, "rm", "-f", langfuse, check=False)
        stack = Stack()
        self.addCleanup(stack.remove)
        stack.start(
            L3_REGISTRY_PROJECT=registry, L3_REGISTRY_DSN="postgresql://synthetic@nowhere/none",
            L3_MCP_KEY="sk-synthetic", L3_LF_PUBLIC_KEY="pk-lf-synthetic", L3_LF_SECRET_KEY="sk-lf-synthetic",
            LLMOPS_ENV_FILE="/nonexistent")
        api = Api(stack.port, stack.admin)
        l3, proxy = (f"{stack.env['L3_PROJECT']}-{name}-1" for name in ("l3", "lf-proxy"))
        networks = json.loads(docker("inspect", l3))[0]["NetworkSettings"]["Networks"]
        for name, details in networks.items():
            with self.subTest(name):
                self.assertEqual(reach(registry + "_l3-link", details["IPAddress"], 8000), "closed")
        info = json.loads(docker("inspect", proxy))[0]
        self.assertTrue(info["HostConfig"]["ReadonlyRootfs"])
        self.assertEqual(info["HostConfig"]["CapDrop"], ["ALL"])
        self.assertNotIn("synthetic", json.dumps(info["Config"]["Env"]))
        export = "import asyncio, telemetry, uuid; print(asyncio.run(telemetry.export_call(uuid.uuid4().hex, 1, 1, True)))"
        self.assertEqual(docker("exec", l3, PYTHON, "-c", export), "accepted")
        docker("kill", langfuse)
        self.assertEqual(docker("exec", l3, PYTHON, "-c", export), "failed")
        self.assertEqual(api.post("policies", stack.admin, {"tenant": "t"})[0], 200)
        docker("start", langfuse)
        wait(lambda: docker("exec", l3, PYTHON, "-c", export) == "accepted")

        # A Langfuse that answers with 600 MiB cannot fill L3's memory.
        docker("rm", "-f", langfuse)
        docker("run", "-d", "--name", langfuse, "--network", registry + "_lf-link", "-e", "BIG=1",
               "--entrypoint", PYTHON, IMAGES["LITELLM_IMAGE"], "-c", UPSTREAM, "3000")
        memory = ("import pathlib; f = pathlib.Path('/sys/fs/cgroup/memory.stat').read_text().split();"
                  "print(int(f[f.index('anon') + 1]) >> 20)")
        # In one process, so that its own peak shows whether a body was held.
        repeat = ("import asyncio, resource, telemetry, uuid\n"
                  "async def main():\n"
                  "    await telemetry.export_call(uuid.uuid4().hex, 1, 1, True)\n"
                  "    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
                  "    print(*[await telemetry.export_call(uuid.uuid4().hex, 1, 1, True) for _ in range(5)])\n"
                  "    print((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) >> 10)\n"
                  "asyncio.run(main())")
        def reached():
            docker("exec", l3, PYTHON, "-c", export)
            return docker("logs", langfuse) != ""
        wait(reached)
        before = int(docker("exec", l3, PYTHON, "-c", memory))
        users = ["u" + secrets.token_hex(4) for _ in range(5)]
        for name in users:
            api.ok("issue", stack.admin, tenant="big", id=name, role="user")
        exporter = subprocess.Popen(["docker", "exec", l3, PYTHON, "-c", repeat], stdout=subprocess.PIPE, text=True)
        control, slowest = Api(stack.control, stack.admin), 0
        for name in users:
            begin = time.monotonic()
            self.assertEqual(control.post("disable", stack.admin, {"tenant": "big", "id": name})[0], 200)
            slowest = max(slowest, time.monotonic() - begin)
        outcomes, growth = exporter.communicate(timeout=60)[0].splitlines()
        self.assertEqual(outcomes, " ".join(["failed"] * 5))
        self.assertLess(int(growth), 20)
        self.assertLess(int(docker("exec", l3, PYTHON, "-c", memory)) - before, 20)
        self.assertLess(slowest, 1)
        self.assertEqual(docker("inspect", "-f", "{{.RestartCount}}", l3), "0")


@unittest.skipIf(NO_DOCKER, "docker is not installed")
class Week1Tests(unittest.TestCase):
    def test_all_commands(self):
        project = "sovereignai-week1-" + secrets.token_hex(4)
        self.addCleanup(docker, "volume", "rm", project + "-l3", check=False)
        with tempfile.TemporaryDirectory() as state:
            os.chmod(state, 0o700)
            base = {k: v for k, v in os.environ.items() if not k.startswith(("L3_", "WEEK1_"))}
            env = {**base, "WEEK1_PROJECT": project, "WEEK1_PORT": str(free_port()), "WEEK1_CONTROL_PORT": str(free_port()),
                   "WEEK1_STATE_DIR": state, "L3_ADMIN": secrets.token_urlsafe(32), "LLMOPS_ENV_FILE": "/nonexistent",
                   "SOVEREIGNAI_IMAGES": IMAGES["SOVEREIGNAI_IMAGE_MODE"]}
            def week1(command):
                result = subprocess.run(["sh", str(ROOT / "scripts/week1/week1-isolated.sh"), command],
                                        env=env, capture_output=True, text=True, timeout=150)
                self.assertEqual(result.returncode, 0, f"{command}: {result.stdout} {result.stderr}")
                return result.stdout
            try:
                for command in ("preflight", "up", "up"):
                    week1(command)
                self.assertIn("56 项断言", week1("flow"))
                self.assertIn(project + "-l3-1", week1("status"))
            finally:
                week1("down")
            label = "label=com.docker.compose.project=" + project
            self.assertEqual(docker("ps", "-aq", "--filter", label) + docker("network", "ls", "-q", "--filter", label), "")


if __name__ == "__main__":
    unittest.main()
