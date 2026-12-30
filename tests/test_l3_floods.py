"""Attacks that a fast client on the edge's own network can mount.

From the host only about 600 connections a second can be opened, which never
fills the edge. Run these again after changing any timeout or slot number in
haproxy.cfg or http_limits.py, or the edge's sysctls in compose.yaml.
"""

import http.client
import os
import secrets
import subprocess
import time
import unittest

from test_l3_slow_connections import IMAGES, NO_DOCKER, PYTHON, ROOT, Api, Stack


@unittest.skipIf(NO_DOCKER, "docker is not installed")
class FloodTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = Stack()
        cls.addClassCleanup(cls.stack.remove)
        cls.stack.start()
        cls.api = Api(cls.stack.port, cls.stack.admin)
        cls.control = Api(cls.stack.control, cls.stack.admin)

    def flood(self, kind, connections, seconds, credential=""):
        name = f"{self.stack.volume}-flood-{secrets.token_hex(3)}"
        attacker = subprocess.Popen(
            ["docker", "run", "--rm", "--name", name, "--network", self.stack.volume + "_publish",
             "--ulimit", "nofile=65536", "-v", f"{ROOT}/tests/l3_flood_client.py:/flood.py:ro",
             "--entrypoint", PYTHON, IMAGES["LITELLM_IMAGE"], "/flood.py", kind, str(connections), str(seconds), credential],
            stdout=subprocess.PIPE, text=True)
        attacker.container = name
        self.addCleanup(self.end, attacker)
        self.assertEqual(attacker.stdout.readline(), "started\n")
        return attacker

    def end(self, attacker):
        subprocess.run(["docker", "rm", "-f", attacker.container], capture_output=True)
        if not attacker.stdout.closed:
            attacker.communicate(timeout=30)

    def finish(self, attacker, label, *timings):
        self.assertIsNone(attacker.poll(), "the attack ended before the measurement did")
        self.end(attacker)
        print(f"\n{label}: " + ", ".join(f"{len(t)} ok, slowest {max(t):.2f}s" for t in timings))
        for service in ("l3", "edge"):
            restarts = subprocess.run(
                ["docker", "inspect", "-f", "{{.RestartCount}}", f"{self.stack.volume}-{service}-1"],
                capture_output=True, text=True).stdout.strip()
            self.assertEqual(restarts, "0", service)

    def timed(self, api, op, body, expected=200):
        begin = time.monotonic()
        status, answer = api.post(op, api.admin, body, timeout=15)
        self.assertEqual(status, expected, answer)
        return time.monotonic() - begin

    def test_fake_revokes_on_the_main_entry_do_not_delay_the_separate_one(self):
        tenant, _, tokens, _ = self.api.tenant(20)
        attacker = self.flood("revoke", 3900, 25)
        time.sleep(4)
        times = []
        for name in tokens:
            times.append(self.timed(self.control, "disable", {"tenant": tenant, "id": name}))
            time.sleep(0.5)
        self.finish(attacker, "disable on the separate entry", times)
        self.assertLess(max(times), 0.5)

    def test_one_agent_with_slow_bodies_does_not_block_other_users(self):
        tenant, _, tokens, _ = self.api.tenant(1)
        attacker = self.flood("body", 420, 40, next(iter(tokens.values())))
        # From the start: refused uploads must give their slots back at once.
        times = self.other_users(tenant, 25)
        self.finish(attacker, "other users", times)
        self.assertLess(max(times), 2)

    def other_users(self, tenant, seconds):
        times = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            times.append(self.timed(self.api, "policies", {"tenant": tenant}))
            time.sleep(0.25)
        return times

    def test_unfinished_uploads_without_a_credential_hold_no_slot(self):
        tenant, *_ = self.api.tenant(1)
        for kind in ("refused", "upload"):
            with self.subTest(kind):
                attacker = self.flood(kind, 450, 30)
                times = self.other_users(tenant, 14)
                self.finish(attacker, f"other users, {kind}", times)
                self.assertLess(max(times), 2)

    def test_clients_that_do_not_read_console_files_block_nobody(self):
        assets = ROOT / "control-plane/console/dist/assets"
        largest = max(assets.glob("*"), key=lambda f: f.stat().st_size, default=None)
        if largest is None or not (assets.parent / "index.html").is_file():
            if os.environ.get("CI"):
                self.fail("needs console files in control-plane/console/dist")
            self.skipTest("the console is not built")
        self.assertGreater(largest.stat().st_size, 400_000, "too small to fill a socket buffer")
        tenant, *_ = self.api.tenant(1)
        attacker = self.flood("unread", 450, 30, f"/console/assets/{largest.name}")
        times = self.other_users(tenant, 14)
        self.finish(attacker, "other users, unread", times)
        self.assertLess(max(times), 2)

    def test_mass_uploads_do_not_exhaust_the_edge_memory(self):
        # This one uses up the edge's CPU, so the main entry is not expected to
        # answer. The separate entry must, which needs the edge to stay alive.
        tenant, _, tokens, _ = self.api.tenant(5)
        attacker = self.flood("blast", 4100, 40)
        time.sleep(3)
        times = [self.timed(self.control, "disable", {"tenant": tenant, "id": name}) for name in tokens]
        time.sleep(5)
        self.finish(attacker, "disable during mass uploads", times)
        # What it left behind keeps the main entry busy for about ten seconds.
        deadline = time.monotonic() + 30
        while self.timed(self.api, "policies", {"tenant": tenant}) > 0.5:
            self.assertLess(time.monotonic(), deadline, "the main entry did not recover")

    def test_connections_without_a_credential_do_not_block_the_main_entry(self):
        tenant, *_ = self.api.tenant(1)
        # `squat` reconnects at once when refused; `requests` is the plain attack.
        for kind in ("requests", "squat"):
            with self.subTest(kind):
                attacker = self.flood(kind, 4100, 30)
                time.sleep(6)
                times = []
                for _ in range(20):
                    times.append(self.timed(self.api, "policies", {"tenant": tenant}))
                    time.sleep(0.5)
                self.finish(attacker, f"main entry, {kind}", times)
                self.assertLess(max(times), 3)

    def test_a_full_size_mcp_request_is_still_delivered(self):
        _, _, tokens, tasks = self.api.tenant(1)
        (name, token), = tokens.items()
        call = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"read_ticket","arguments":{"task":"%s"}}}'
                % tasks[name]).encode()

        connection = http.client.HTTPConnection("127.0.0.1", self.stack.port, timeout=15)
        self.addCleanup(connection.close)
        connection.request("POST", "/mcp", call + b" " * (1024 * 1024 - len(call)), {
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn(b'"allowed"', response.read())


if __name__ == "__main__":
    unittest.main()
