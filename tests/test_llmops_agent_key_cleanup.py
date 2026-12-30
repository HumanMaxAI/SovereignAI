"""Agent setup must converge on one valid key after a forced exit at any step.

The real ``manage.py setup`` runs in a child process against a local HTTP
gateway fixture and is ended with SIGKILL, so no cleanup handler can help it.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps/mcp-check"

# Runs manage.py setup and kills the process at step KILL_AT, given by
# number or name. A step is the moment before or after each gateway call and each write to disk.
CHILD = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import manage
kill_at, step = os.environ["KILL_AT"], 0
def tick(label):
    global step
    step += 1
    if kill_at in (str(step), label):
        print("KILLED", label, file=sys.stderr, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
def wrap(owner, attr, label):
    real = getattr(owner, attr)
    def call(*args, **kwargs):
        name = label(args)
        tick("before " + name)
        result = real(*args, **kwargs)
        tick("after " + name)
        return result
    setattr(owner, attr, call)
wrap(manage, "api", lambda a: a[0].split("?")[0])
wrap(manage.os, "pwrite", lambda a: "ledger " + a[1].decode().split()[0])
wrap(manage.os, "replace", lambda a: "credentials")
manage.configure()
manage.setup()
print("STEPS", step)
"""


class Gateway:
    """Stateful stand-in for the LiteLLM endpoints used by setup."""

    def __init__(self):
        self.lock = threading.RLock()
        self.servers, self.agents, self.keys = [], [], {}
        self.fail = set()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                key = self.headers["Authorization"].removeprefix("Bearer ")
                with gateway.lock:
                    code, reply = gateway.respond(self.command, self.path, body, key)
                data = json.dumps(reply).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # The killed client is gone.

            do_GET = do_POST = do_PATCH = handle_one

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def add_key(self, **fields):
        key = "sk-" + secrets.token_hex(8)
        token = hashlib.sha256(key.encode()).hexdigest()
        self.keys[token] = dict(fields, token=token)
        return key, token

    def valid(self, key):
        return hashlib.sha256(key.encode()).hexdigest() in self.keys

    def respond(self, method, target, body, key):
        url = urlsplit(target)
        path = url.path
        if path in self.fail:
            return 500, {"error": "unavailable"}
        if path == "/mcp-rest/tools/list":
            if not self.valid(key):
                return 401, {"error": "invalid key"}
            return 400, {"error": "x-litellm-trace-id is required"}
        if key != "master":
            return 403, {}
        if path == "/v1/mcp/server":
            if method == "GET":
                return 200, self.servers
            self.servers.append(dict(body, server_id=body["server_name"] + "-id"))
            return 200, self.servers[-1]
        if path == "/v1/agents":
            if method == "GET":
                return 200, self.agents
            self.agents.append(dict(body, agent_id="agent-1", created_by="default_user_id"))
            return 200, self.agents[-1]
        if path == "/key/generate":
            key, token = self.add_key(**body)
            return 200, dict(body, key=key, token=token)
        if path == "/key/list":
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            rows = [row for row in self.keys.values() if row.get("key_alias") == query["key_alias"]]
            return 200, {"keys": rows, "total_count": len(rows)}
        if path == "/key/delete":
            found = [token for token in body["keys"]
                     if self.keys.pop(token if len(token) == 64 else
                                      hashlib.sha256(token.encode()).hexdigest(), None)]
            return (200, {"deleted_keys": found}) if found else (404, {"error": "No keys found"})
        return 404, {}


class AgentKeyCleanup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    def gateway(self):
        gateway = Gateway()
        self.addCleanup(gateway.close)
        return gateway

    def setup_run(self, gateway, creds, kill_at=0):
        env_file = Path(str(creds) + ".gateway")
        env_file.write_text(f"LITELLM_PORT={gateway.port}\nLITELLM_MASTER_KEY=master\n")
        env = {
            "PATH": os.environ["PATH"],
            "LLMOPS_ENV_FILE": str(env_file),
            "LLMOPS_AGENT_FILE": str(creds),
            "KILL_AT": str(kill_at),
        }
        return subprocess.run([sys.executable, "-c", CHILD, str(APP)], env=env,
                              capture_output=True, text=True, timeout=60)

    def assert_single_valid_key(self, gateway, creds, extra=()):
        key = dict(line.split("=", 1) for line in creds.read_text().splitlines())["AGENT_KEY"]
        digest = hashlib.sha256(key.encode()).hexdigest()
        self.assertEqual(set(gateway.keys), {digest, *extra})
        self.assertNotIn(key, Path(str(creds) + ".lock").read_text())
        return digest

    def prepare(self, scenario, creds):
        """Return a gateway in the state the interrupted run starts from."""
        gateway = self.gateway()
        if scenario == "first run":
            return gateway
        first = self.setup_run(gateway, creds)
        self.assertEqual(first.returncode, 0, first.stderr)
        if scenario == "renewal":  # The recorded key expired and was removed.
            gateway.keys.clear()
        else:  # An earlier forced exit left an unused key to revoke.
            creds.unlink()
        return gateway

    def test_forced_exit_at_every_step_converges_to_one_key(self):
        def attempt(scenario, kill_at):
            folder = Path(tempfile.mkdtemp(dir=self.path))
            creds = folder / "creds"
            gateway = self.prepare(scenario, creds)
            _, foreign = gateway.add_key(key_alias="user-key", metadata={})
            killed = self.setup_run(gateway, creds, kill_at)
            if killed.returncode == 0:
                return None
            self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
            rerun = self.setup_run(gateway, creds)
            self.assertEqual(rerun.returncode, 0, (killed.stderr, rerun.stderr))
            self.assert_single_valid_key(gateway, creds, {foreign})
            return killed.stderr.split("KILLED ")[1].strip()

        expected = {
            "first run": {"before ledger pending", "after ledger pending",
                          "before /key/generate", "after /key/generate",
                          "before credentials", "after credentials",
                          "before ledger bound", "after ledger bound"},
            "renewal": {"after /key/generate", "after credentials", "after ledger gone"},
            "revocation": {"before /key/delete", "after /key/delete",
                           "before ledger gone", "after ledger gone",
                           "after /key/generate", "after credentials"},
        }
        for scenario, required in expected.items():
            with self.subTest(scenario=scenario):
                creds = Path(tempfile.mkdtemp(dir=self.path)) / "creds"
                whole = self.setup_run(self.prepare(scenario, creds), creds)
                steps = int(whole.stdout.split("STEPS ")[1])
                with ThreadPoolExecutor(6) as pool:
                    labels = list(pool.map(lambda n: attempt(scenario, n), range(1, steps + 1)))
                self.assertNotIn(None, labels)
                self.assertLessEqual(required, set(labels))

    def test_rerun_leaves_other_credential_files_and_unmarked_keys_alone(self):
        gateway = self.gateway()
        # Same file name in two directories, as on two hosts with equal paths.
        first, second = self.path / "a/creds", self.path / "b/creds"
        first.parent.mkdir()
        second.parent.mkdir()
        self.assertEqual(self.setup_run(gateway, second).returncode, 0)
        other = self.assert_single_valid_key(gateway, second)
        prefix = next(iter(gateway.keys.values()))["key_alias"].rsplit("-", 1)[0]
        _, unmarked = gateway.add_key(key_alias=prefix + "-0123abcd", agent_id="agent-1",
                                      metadata={"owner": "SovereignAI OPC"})
        killed = self.setup_run(gateway, first, "before credentials")
        self.assertEqual(killed.returncode, -signal.SIGKILL)
        self.assertEqual(len(gateway.keys), 3)
        self.assertEqual(self.setup_run(gateway, first).returncode, 0)
        mine = self.assert_single_valid_key(gateway, first, {other, unmarked})
        self.assertNotEqual(mine, other)
        self.assertEqual(self.setup_run(gateway, second).returncode, 0)
        self.assertEqual(self.assert_single_valid_key(gateway, second, {mine, unmarked}), other)

    def test_alias_without_matching_marker_is_not_revoked(self):
        gateway, creds = self.gateway(), self.path / "creds"
        self.assertEqual(self.setup_run(gateway, creds).returncode, 0)
        row = next(iter(gateway.keys.values()))
        row["metadata"] = {"owner": "someone else"}
        creds.unlink()
        self.assertEqual(self.setup_run(gateway, creds).returncode, 0)
        self.assertIn(row["token"], gateway.keys)

    def test_marker_holds_no_path_or_user_name(self):
        gateway, creds = self.gateway(), self.path / "creds"
        self.assertEqual(self.setup_run(gateway, creds).returncode, 0)
        row = next(iter(gateway.keys.values()))
        self.assertRegex(row["metadata"]["setup_id"], r"^[0-9a-f]{32}$")
        self.assertNotIn(str(self.path), json.dumps(row))
        self.assertEqual(set(row["metadata"]), {"purpose", "owner", "setup_id"})

    def test_lookup_or_revoke_failure_is_reported_and_retried(self):
        for path in ("/key/list", "/key/delete"):
            with self.subTest(path=path):
                creds = Path(tempfile.mkdtemp(dir=self.path)) / "creds"
                gateway = self.prepare("revocation", creds)
                gateway.fail.add(path)
                before = set(gateway.keys)
                failed = self.setup_run(gateway, creds)
                self.assertEqual(failed.returncode, 1, failed.stderr)
                self.assertIn("rerun setup", failed.stderr)
                self.assertNotIn("Traceback", failed.stderr)
                self.assertEqual(set(gateway.keys), before)
                gateway.fail.clear()
                self.assertEqual(self.setup_run(gateway, creds).returncode, 0)
                self.assert_single_valid_key(gateway, creds)

    def test_concurrent_setups_after_forced_exit_keep_one_key(self):
        gateway, creds = self.gateway(), self.path / "creds"
        self.setup_run(gateway, creds, "after /key/generate")
        self.assertEqual(len(gateway.keys), 1)
        with ThreadPoolExecutor(2) as pool:
            runs = list(pool.map(lambda _: self.setup_run(gateway, creds), range(2)))
        self.assertEqual([run.returncode for run in runs], [0, 0], [run.stderr for run in runs])
        self.assert_single_valid_key(gateway, creds)

    def test_torn_ledger_line_is_ignored_and_not_extended(self):
        gateway, creds = self.gateway(), self.path / "creds"
        Path(str(creds) + ".lock").write_text("pending 0123")
        self.assertEqual(self.setup_run(gateway, creds).returncode, 0)
        creds.unlink()
        self.assertEqual(self.setup_run(gateway, creds).returncode, 0)
        self.assert_single_valid_key(gateway, creds)


if __name__ == "__main__":
    unittest.main()
