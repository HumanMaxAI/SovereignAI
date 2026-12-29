import importlib.util
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps/mcp-check"
spec = importlib.util.spec_from_file_location("manage_agent_setup", APP / "manage.py")
manage = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(APP), *sys.path]), patch.dict(sys.modules):
    spec.loader.exec_module(manage)


def agent_response(scope, agent_id="agent-1", **overrides):
    agent = {
        "agent_id": agent_id,
        "agent_name": manage.name,
        "agent_card_params": dict(manage.card),
        "object_permission": scope,
        "litellm_params": {
            "make_public": False,
            "require_trace_id_on_calls_by_agent": True,
        },
        "created_by": "default_user_id",
        "enabled": True,
    }
    agent.update(overrides)
    return agent


def expected_scope():
    servers = {s["server_name"]: s["server_id"] for s in expected_servers()}
    permissions = {servers[label]: allowed for label, allowed in manage.tools.items()}
    return {
        "mcp_servers": list(permissions),
        "mcp_tool_permissions": permissions,
        "agents": [],
    }


def expected_servers():
    return [
        {
            "server_name": label,
            "url": url,
            "transport": "http",
            "server_id": label + "-id",
        }
        for label, url in manage.endpoints.items()
    ]


class AgentSetupConcurrency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.private = self.path / "creds"

    def test_setup_serializes_same_credential_file(self):
        servers, agents, keys = [], [], []

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                if data:
                    if any(s["server_name"] == data["server_name"] for s in servers):
                        raise HTTPError(path, 400, "", {}, io.BytesIO(b"exists"))
                    servers.append(dict(data, server_id=data["server_name"] + "-id"))
                    return servers[-1]
                time.sleep(0.03)
                return list(servers)
            if path == "/v1/agents":
                time.sleep(0.03)
                if data:
                    agent = dict(data, agent_id="agent-1", created_by="default_user_id")
                    agents.append(agent)
                    return agent
                return list(agents)
            if path.startswith("/v1/agents/"):
                return agents[0]
            if path == "/key/generate":
                keys.append(data)
                return dict(data, key=f"test-key-{len(keys)}")
            if path == "/mcp-rest/tools/list":
                raise HTTPError(path, 400, "", {}, io.BytesIO(b"x-litellm-trace-id"))
            self.fail(path)

        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            try:
                manage.setup()
                results.append("ok")
            except BaseException as error:  # noqa: BLE001  # surface worker failure
                results.append(error)

        with patch.object(manage, "api", api), patch.object(
            manage, "private", self.private, create=True
        ):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertEqual(results, ["ok", "ok"])
            self.assertEqual((len(agents), len(keys)), (1, 1))
            self.assertEqual(
                manage.settings(self.private),
                {"AGENT_ID": "agent-1", "AGENT_KEY": "test-key-1"},
            )
            lock = Path(str(self.private) + ".lock")
            self.assertTrue(lock.is_file())
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)

    def test_setup_reads_credentials_after_waiting_for_lock(self):
        scope = expected_scope()
        existing = agent_response(scope)
        started, release = threading.Event(), threading.Event()
        keys = []

        def holder():
            with manage.credential_lock(self.private):
                started.set()
                self.assertTrue(release.wait(5))

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                return expected_servers()
            if path == "/v1/agents":
                return [existing]
            if path == "/key/generate":
                keys.append(data)
                return dict(data, key="unused")
            if path == "/mcp-rest/tools/list":
                raise HTTPError(path, 400, "", {}, io.BytesIO(b"x-litellm-trace-id"))
            self.fail(path)

        thread_holder = threading.Thread(target=holder)
        thread_holder.start()
        self.assertTrue(started.wait(5))
        result = []

        def worker():
            try:
                manage.setup()
                result.append("ok")
            except BaseException as error:  # noqa: BLE001
                result.append(error)

        with patch.object(manage, "api", api), patch.object(
            manage, "private", self.private, create=True
        ):
            thread_worker = threading.Thread(target=worker)
            thread_worker.start()
            time.sleep(0.15)
            self.private.write_text("AGENT_ID=agent-1\nAGENT_KEY=existing-key\n")
            release.set()
            thread_worker.join(10)
            thread_holder.join(10)
            self.assertEqual(result, ["ok"])
            self.assertEqual(keys, [])
            self.assertEqual(
                manage.settings(self.private),
                {"AGENT_ID": "agent-1", "AGENT_KEY": "existing-key"},
            )

    def test_lock_timeout_reports_clear_error_without_api_calls(self):
        started, release = threading.Event(), threading.Event()

        def holder():
            with manage.credential_lock(self.private):
                started.set()
                self.assertTrue(release.wait(5))

        thread_holder = threading.Thread(target=holder)
        thread_holder.start()
        self.assertTrue(started.wait(5))

        def api(*args, **kwargs):
            self.fail("api must not be called while lock is unavailable")

        try:
            with patch.dict(os.environ, {"LLMOPS_AGENT_LOCK_TIMEOUT": "0.2"}), patch.object(
                manage, "api", api
            ), patch.object(manage, "private", self.private, create=True):
                with self.assertRaises(SystemExit) as caught:
                    manage.setup()
                self.assertIn("Timed out after 0.2s waiting for agent setup lock", str(caught.exception))
                self.assertFalse(self.private.exists())
        finally:
            release.set()
            thread_holder.join(10)

    def test_lock_file_permissions_regular_file_and_no_symlink_follow(self):
        lock_path = Path(str(self.private) + ".lock")
        lock_path.write_text("")
        os.chmod(lock_path, 0o644)
        with manage.credential_lock(self.private, timeout=2):
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)
            self.assertTrue(stat.S_ISREG(lock_path.stat().st_mode))

        target = self.path / "target"
        target.write_text("untouched")
        os.chmod(target, 0o644)
        lock_path.unlink()
        lock_path.symlink_to(target)
        with self.assertRaises(SystemExit) as caught:
            with manage.credential_lock(self.private, timeout=2):
                self.fail("symlink lock must be refused")
        self.assertIn("Refusing to follow symlink", str(caught.exception))
        self.assertEqual(target.read_text(), "untouched")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)

    def test_lock_released_when_holder_process_is_killed(self):
        program = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(APP)!r})\n"
            "from manage import credential_lock\n"
            "from pathlib import Path\n"
            "with credential_lock(Path(sys.argv[1])):\n"
            "    print('locked', flush=True)\n"
            "    time.sleep(60)\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", program, str(self.private)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(process.stdout.readline().strip(), "locked")
            with self.assertRaises(SystemExit):
                with manage.credential_lock(self.private, timeout=0.2):
                    self.fail("lock should be held by child process")
            process.kill()
            process.wait(timeout=5)
            with manage.credential_lock(self.private, timeout=2):
                pass
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def test_key_generate_write_failure_revokes_new_key(self):
        scope = expected_scope()
        servers = expected_servers()
        deleted = []
        secret_key = "synthetic-secret-key-value"

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                return servers
            if path == "/v1/agents":
                if data:
                    return dict(data, agent_id="agent-1", created_by="default_user_id")
                return []
            if path == "/key/generate":
                return dict(
                    data,
                    key=secret_key,
                    key_alias="sovereign-mcp-check-test1234",
                )
            if path == "/key/delete":
                deleted.append(data)
                return {"deleted": True}
            self.fail(path)

        with patch.object(manage, "api", api), patch.object(
            manage, "private", self.private, create=True
        ), patch.object(manage.os, "replace", side_effect=OSError("simulated write failure")):
            with self.assertRaises(SystemExit) as caught:
                manage.setup()
            message = str(caught.exception)
            self.assertIn("revoked newly generated key sovereign-mcp-check-test1234", message)
            self.assertNotIn(secret_key, message)
            self.assertEqual(deleted, [{"keys": [secret_key]}])
            self.assertFalse(self.private.exists())
            self.assertEqual(
                sorted(path.name for path in self.path.iterdir()),
                ["creds.lock"],
            )
        self.assertLessEqual(len(scope["mcp_servers"]), 3)

    def test_key_generate_write_failure_and_revoke_failure_reports_alias_only(self):
        servers = expected_servers()
        deleted = []
        secret_key = "synthetic-secret-key-value"
        alias = "sovereign-mcp-check-failed99"

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                return servers
            if path == "/v1/agents":
                if data:
                    return dict(data, agent_id="agent-1", created_by="default_user_id")
                return []
            if path == "/key/generate":
                return dict(data, key=secret_key, key_alias=alias)
            if path == "/key/delete":
                deleted.append(data)
                raise HTTPError(path, 500, "error", {}, io.BytesIO(b"failed"))
            self.fail(path)

        with patch.object(manage, "api", api), patch.object(
            manage, "private", self.private, create=True
        ), patch.object(manage.os, "replace", side_effect=OSError("simulated write failure")):
            with self.assertRaises(SystemExit) as caught:
                manage.setup()
            message = str(caught.exception)
            self.assertIn(alias, message)
            self.assertIn("failed to revoke", message)
            self.assertNotIn(secret_key, message)
            self.assertEqual(deleted, [{"keys": [secret_key]}])
            self.assertFalse(self.private.exists())
            self.assertEqual(
                sorted(path.name for path in self.path.iterdir()),
                ["creds.lock"],
            )

    def test_ensure_servers_handles_concurrent_create_conflict(self):
        registered = []
        attempted = []

        def api(path, data=None, key=None, **kwargs):
            if path != "/v1/mcp/server":
                self.fail(path)
            if data:
                attempted.append(data["server_name"])
                if data["server_name"] == "clock" and attempted.count("clock") == 1:
                    registered.append(dict(data, server_id="clock-id"))
                    raise HTTPError(path, 400, "conflict", {}, io.BytesIO(b"already exists"))
                registered.append(dict(data, server_id=data["server_name"] + "-id"))
                return registered[-1]
            return list(registered)

        with patch.object(manage, "api", api):
            ids = manage.ensure_servers()
        self.assertEqual(
            ids,
            {"clock": "clock-id", "weather": "weather-id", "context7": "context7-id"},
        )
        self.assertEqual(attempted, ["clock", "weather", "context7"])
