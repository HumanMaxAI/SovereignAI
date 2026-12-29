import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "llmops/stack.sh"
APP = ROOT / "apps/mcp-check"
spec = importlib.util.spec_from_file_location("manage_mcp", APP / "manage.py")
manage = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(APP), *sys.path]), patch.dict(sys.modules):
    spec.loader.exec_module(manage)


class Unified(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.env = dict(os.environ, LLMOPS_ENV_FILE=str(self.path / ".env"),
                        LLMOPS_NETWORK_CIDR="10.239.240.0/24", LLMOPS_PROJECT_NAME="combined-test",
                        LLMOPS_MCP="0", LLMOPS_LANGFUSE="0", LLMOPS_AGENT="0")
        subprocess.check_call([STACK, "init-langfuse"], env=self.env, stdout=subprocess.DEVNULL)

    def config(self, *args, **flags):
        return json.loads(subprocess.check_output([STACK, "opc", *args, "config", "--format", "json"],
                                                  env=dict(self.env, **flags)))

    def test_guardrails_are_opt_in_and_disable_response_cache(self):
        policy = (ROOT / "control-plane/guardrails/litellm.yaml").read_text()
        for args in [("opc", "minimal"), ("opc", "standard"), ("opc", "advanced"), ("enterprise",)]:
            for enabled in ("0", "1"):
                with self.subTest(args=args, enabled=enabled):
                    config = json.loads(subprocess.check_output(
                        [STACK, *args, "config", "--format", "json"],
                        env=dict(self.env, LLMOPS_GUARDRAILS=enabled,
                                 CUSTOMER_PLAINTEXT_AGENTS="fixture-id",
                                 CUSTOMER_INTERNAL_BASES="http://inference:11434",
                                 OPC_RESPONSE_CACHE="true", ENTERPRISE_RESPONSE_CACHE="true")))
                    routes = config["configs"]["routes"]["content"]
                    gateway = config["services"]["litellm"]["environment"]
                    self.assertEqual(policy in routes, enabled == "1")
                    self.assertEqual("customer_policy.handler" in routes, enabled == "1")
                    mounts = config["services"]["litellm"]["volumes"]
                    self.assertEqual(any(v["target"].endswith("/customer_policy.py") for v in mounts),
                                     enabled == "1")
                    self.assertEqual(gateway.get("CUSTOMER_PLAINTEXT_AGENTS"),
                                     "fixture-id" if enabled == "1" else None)
                    self.assertEqual(gateway.get("CUSTOMER_INTERNAL_BASES"),
                                     "http://inference:11434" if enabled == "1" else None)
                    self.assertEqual("guardrails:" in routes, enabled == "1")
                    self.assertIn("cache_policy.handler", routes)
                    self.assertEqual("lf_export.handler" in routes, "advanced" in args)
                    cache = "false" if enabled == "1" else "true"
                    self.assertIn("  cache: " + cache + "\n", routes)
                    self.assertEqual(gateway["RESPONSE_CACHE_ENABLED"], cache)
        with self.assertRaises(subprocess.CalledProcessError):
            self.config("minimal", LLMOPS_GUARDRAILS="typo")

    def test_presets(self):
        flags = dict(LLMOPS_AGENT="1", LLMOPS_MCP="1", LLMOPS_LANGFUSE="1")
        minimal = self.config("minimal", **flags)
        standard = self.config("standard", **flags)
        advanced = self.config("advanced")
        core = {"litellm", "inference", "redis", "postgres", "postgres-init", "litellm-migrate"}
        tools = {"mcp-agent", "clock", "weather"}
        observability = {"langfuse", "lf-worker", "lf-db", "lf-db-init", "lf-minio",
                         "lf-minio-init", "lf-clickhouse", "lf-redis"}
        self.assertEqual(set(minimal["services"]), core)
        self.assertEqual(set(standard["services"]), core | tools)
        self.assertEqual(set(advanced["services"]), core | tools | observability)
        routes = minimal["services"]["litellm"]["environment"]["EXTRA_ROUTES"]
        self.assertTrue(routes)
        for config in (standard, advanced):
            self.assertEqual(config["services"]["litellm"]["environment"]["EXTRA_ROUTES"], routes)
        self.assertEqual(set(advanced["services"]), set(self.config("unified")["services"]))
        for conf in (standard, advanced):
            self.assertEqual(minimal["name"], conf["name"])
            self.assertEqual(minimal["volumes"]["ollama-models"], conf["volumes"]["ollama-models"])

    def test_optional_profiles_do_not_leak(self):
        secrets = self.path / ".env.langfuse"
        secrets.unlink()
        for preset in ("minimal", "standard"):
            config = self.config(preset, COMPOSE_PROFILES="advanced")
            self.assertNotIn("langfuse", config["services"])
            gateway = config["services"]["litellm"]
            self.assertNotIn("LANGFUSE_SECRET_KEY", gateway["environment"])
            self.assertNotIn("lf-link", gateway["networks"])
            self.assertEqual("tools" in gateway["networks"], preset == "standard")
        self.assertFalse(secrets.exists())
        secrets.write_text("LF_PUBLIC=test\nLF_SECRET=test\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.config("advanced")

    def test_menu_and_downgrade(self):
        docker = self.path / "docker"
        docker.write_text("""#!/bin/sh
case "$1" in
  info) exit 0 ;;
  volume) exit 0 ;;
  run) echo '{}' ;;
  ps) echo 'eee mcp-agent'; echo 'aaa clock'; echo 'bbb postgres'; echo 'ccc unrelated'; echo 'ddd lf-db' ;;
  stop) echo "$@" ;;
  compose)
    case "$*" in
      *"config --format json"*) echo '{"volumes":{"ollama-models":{"name":"models"}},"services":{"litellm":{"image":"pinned","environment":{"MODEL_NAME":"chat"}}}}' ;;
      *"port litellm 4000"*) echo 127.0.0.1:4000 ;;
      *"up -d --wait litellm clock weather"*) echo tools ;;
      *"up -d --wait"*) echo "$LLMOPS_PRESET" ;;
      *) exit 44 ;;
    esac ;;
  *) exit 45 ;;
esac
""")
        docker.chmod(0o700)
        python = self.path / "python3"
        python.write_text(f"""#!/bin/sh
case "$1" in
    */apps/mcp-check/manage.py) echo "$2" ;;
    *) exec "{sys.executable}" "$@" ;;
esac
""")
        python.chmod(0o700)
        env = dict(self.env, PATH=str(self.path) + ":" + os.environ["PATH"])
        for choice, mode in (("", "minimal"), ("2", "standard"), ("1", "minimal")):
            result = subprocess.run([STACK], input=choice + "\n", env=env, text=True,
                                    capture_output=True, check=True)
            expected = (["tools", "setup", mode, "stop ddd"] if mode == "standard"
                        else [mode, "stop eee aaa ddd"])
            self.assertEqual(result.stdout.splitlines(), expected)
        result = subprocess.run([STACK, "opc"], input="9\nq\n", env=env, text=True,
                                capture_output=True, check=True)
        self.assertEqual(result.stdout, "")

    def test_profiles(self):
        self.assertNotIn("clock", self.config()["services"])
        mcp = self.config(LLMOPS_MCP="1")
        self.assertIn("weather", mcp["services"])
        self.assertNotIn("mcp-agent", mcp["services"])
        agent = self.config(LLMOPS_AGENT="1")
        self.assertIn("clock", agent["services"])
        self.assertIn("mcp-agent", agent["services"])
        self.assertNotIn("langfuse", agent["services"])
        combined = self.config("unified")
        services = combined["services"]
        self.assertIn("langfuse", services)
        self.assertEqual(set(services["mcp-agent"]["networks"]), {"agents"})
        self.assertFalse(services["mcp-agent"].get("ports"))
        self.assertNotIn("LITELLM_MASTER_KEY", services["mcp-agent"].get("environment", {}))
        for net in ("tools", "agents", "lf-link"):
            self.assertIn(net, services["litellm"]["networks"])
            self.assertTrue(combined["networks"][net]["internal"])
        self.assertEqual(len({n["ipam"]["config"][0]["subnet"] for n in combined["networks"].values()}), 12)
        self.assertEqual(agent["networks"]["tools"], combined["networks"]["tools"])

    def test_setup_reuse_and_renewal(self):
        servers, agents, keys, revoked = [], [], [], []
        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                if data:
                    servers.append(dict(data, server_id=data["server_name"] + "-id"))
                return servers
            if path == "/v1/agents":
                if data:
                    agents.append(dict(data, agent_id="agent-1", created_by="default_user_id"))
                    return agents[0]
                return agents
            if path == "/v1/agents/agent-1":
                return agents[0]
            if path == "/key/generate":
                keys.append(data)
                return dict(data, key=f"test-{len(keys)}")
            if path.startswith("/key/list?"):
                return {"keys": [
                    dict(k, token=manage.key_digest(f"test-{n}"))
                    for n, k in enumerate(keys, 1)
                    if "key_alias=" + k["key_alias"] + "&" in path
                    and manage.key_digest(f"test-{n}") not in revoked
                ]}
            if path == "/key/delete":
                revoked.extend(data["keys"])
                return {"deleted_keys": data["keys"]}
            if path == "/mcp-rest/tools/list":
                code = 401 if key == "expired" else 400
                raise HTTPError(path, code, "", {}, io.BytesIO(b"x-litellm-trace-id"))
            self.fail(path)
        private = self.path / "creds"
        with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
            manage.setup()
            manage.setup()
            self.assertEqual((len(servers), len(agents), len(keys)), (3, 1, 1))
            self.assertEqual(private.stat().st_mode & 0o777, 0o600)
            self.assertEqual(keys[0]["duration"], "24h")
            private.write_text("AGENT_ID=agent-1\nAGENT_KEY=expired\n")
            manage.setup()
            self.assertEqual(manage.settings(private)["AGENT_KEY"], "test-2")
            self.assertEqual(revoked, [manage.key_digest("test-1")])
            servers[0]["url"] = "http://wrong"
            with self.assertRaises(SystemExit):
                manage.setup()
            self.assertEqual(len(keys), 2)

    def test_setup_reuses_recorded_agent_after_restart(self):
        servers, db, listed, keys, patches = [], [], [], [], []

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                if data:
                    servers.append(dict(data, server_id=data["server_name"] + "-id"))
                return servers
            if path == "/v1/agents":
                if data:
                    if any(agent["agent_name"] == data["agent_name"] for agent in db):
                        raise HTTPError(path, 409, "conflict", {}, io.BytesIO(b"conflict"))
                    agent = dict(data, agent_id="agent-1", created_by="default_user_id")
                    db.append(agent)
                    listed.append(agent)
                    return agent
                return listed
            if path == "/v1/agents/agent-1":
                if not db:
                    raise HTTPError(path, 404, "not found", {}, io.BytesIO(b"not found"))
                if kwargs.get("method") == "PATCH":
                    patches.append(data)
                return db[0]
            if path == "/key/generate":
                keys.append(data)
                return dict(data, key=f"test-{len(keys)}")
            if path == "/mcp-rest/tools/list":
                raise HTTPError(path, 400, "", {}, io.BytesIO(b"x-litellm-trace-id"))
            self.fail(path)

        private = self.path / "creds"
        with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
            manage.setup()
            first = private.read_text()
            listed.clear()  # New gateway process: the in-memory registry is empty.
            manage.setup()
            self.assertEqual((len(db), len(keys)), (1, 1))
            self.assertEqual(patches, [{}])
            self.assertEqual(private.read_text(), first)

    def test_setup_upgrade_reuses_recorded_agent_by_id(self):
        permissions = {
            server + "-id": tools for server, tools in manage.tools.items()
        }
        scope = {
            "mcp_servers": list(permissions),
            "mcp_tool_permissions": permissions,
            "agents": [],
        }
        existing = {
            "agent_id": "agent-1",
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
        servers = [{"server_name": s, "url": u, "transport": "http", "server_id": s + "-id"}
                   for s, u in manage.endpoints.items()]
        keys, posts, patches = [], [], []

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                return servers
            if path == "/v1/agents":
                if data:
                    posts.append(data)
                    raise HTTPError(path, 409, "conflict", {}, io.BytesIO(b"conflict"))
                return []
            if path == "/v1/agents/agent-1":
                if kwargs.get("method") == "PATCH":
                    patches.append(data)
                return existing
            if path == "/key/generate":
                keys.append(data)
                return dict(data, key="unused")
            if path == "/mcp-rest/tools/list":
                raise HTTPError(path, 400, "", {}, io.BytesIO(b"x-litellm-trace-id"))
            self.fail(path)

        private = self.path / "creds"
        private.write_text("AGENT_ID=agent-1\nAGENT_KEY=old-key\n")
        with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
            manage.setup()
            self.assertEqual(posts, [])
            self.assertEqual(patches, [{}])
            self.assertEqual(keys, [])
            self.assertEqual(private.read_text(), "AGENT_ID=agent-1\nAGENT_KEY=old-key\n")

    def test_setup_does_not_treat_conflict_as_success(self):
        permissions = {
            server + "-id": tools for server, tools in manage.tools.items()
        }
        scope = {
            "mcp_servers": list(permissions),
            "mcp_tool_permissions": permissions,
            "agents": [],
        }
        existing = {
            "agent_id": "agent-1",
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
        servers = [{"server_name": s, "url": u, "transport": "http", "server_id": s + "-id"}
                   for s, u in manage.endpoints.items()]
        keys, posts = [], []

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                return servers
            if path == "/v1/agents":
                if data:
                    posts.append(data)
                    raise HTTPError(path, 409, "conflict", {}, io.BytesIO(b"conflict"))
                return []
            if path == "/v1/agents/agent-1":
                return existing
            if path == "/key/generate":
                keys.append(data)
                return dict(data, key="unused")
            self.fail(path)

        private = self.path / "creds"
        with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
            with self.assertRaises(SystemExit):
                manage.setup()
            self.assertEqual(len(posts), 1)
            self.assertEqual(keys, [])
            self.assertFalse(private.exists())

    def test_setup_rejects_mismatched_agent(self):
        permissions = {
            server + "-id": tools for server, tools in manage.tools.items()
        }
        scope = {
            "mcp_servers": list(permissions),
            "mcp_tool_permissions": permissions,
            "agents": [],
        }
        base = {
            "agent_id": "agent-1",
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
        servers = [{"server_name": s, "url": u, "transport": "http", "server_id": s + "-id"}
                   for s, u in manage.endpoints.items()]

        def mismatch(mutator):
            agent = dict(base)
            agent["agent_card_params"] = dict(base["agent_card_params"])
            agent["object_permission"] = {
                **base["object_permission"],
                "mcp_servers": list(scope["mcp_servers"]),
                "mcp_tool_permissions": {k: list(v) for k, v in permissions.items()},
                "agents": [],
            }
            agent["litellm_params"] = dict(base["litellm_params"])
            mutator(agent)
            listed = [agent] if agent["agent_name"] == manage.name else []
            keys = []

            def api(path, data=None, key=None, **kwargs):
                if path == "/v1/mcp/server":
                    return servers
                if path == "/v1/agents":
                    return listed
                if path == "/v1/agents/agent-1":
                    return agent
                if path == "/key/generate":
                    keys.append(data)
                    return dict(data, key="unused")
                self.fail(path)

            private = self.path / "creds"
            private.write_text("AGENT_ID=agent-1\nAGENT_KEY=old-key\n")
            with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
                with self.assertRaises(SystemExit):
                    manage.setup()
                self.assertEqual(keys, [])
                self.assertEqual(
                    private.read_text(), "AGENT_ID=agent-1\nAGENT_KEY=old-key\n"
                )

        cases = [
            lambda a: a.update(agent_name="another-agent"),
            lambda a: a.update(created_by="another-user"),
            lambda a: a.update(enabled=False),
            lambda a: a["agent_card_params"].update(url="http://other:8080/"),
            lambda a: a["litellm_params"].update(make_public=True),
            lambda a: a["litellm_params"].update(require_trace_id_on_calls_by_agent=False),
            lambda a: a["object_permission"].update(mcp_servers=[]),
            lambda a: a["object_permission"]["mcp_tool_permissions"].pop("clock-id"),
            lambda a: a["object_permission"]["mcp_tool_permissions"].update(
                {"weather-id": ["utc_time"]}
            ),
            lambda a: a["object_permission"].update(agents=["agent-2"]),
        ]
        for mutator in cases:
            with self.subTest(mutator=mutator):
                mismatch(mutator)

    def test_setup_rejects_duplicate_listed_agents(self):
        scope = {
            "mcp_servers": [],
            "mcp_tool_permissions": {},
            "agents": [],
        }
        servers = [{"server_name": s, "url": u, "transport": "http", "server_id": s + "-id"}
                   for s, u in manage.endpoints.items()]
        agent = {
            "agent_id": "agent-1",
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

        def api(path, data=None, key=None, **kwargs):
            if path == "/v1/mcp/server":
                return servers
            if path == "/v1/agents":
                return [agent, dict(agent, agent_id="agent-2")]
            self.fail(path)

        private = self.path / "creds"
        with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
            with self.assertRaises(SystemExit):
                manage.setup()
            self.assertFalse(private.exists())

    def test_setup_rejects_patch_response_drift_and_unenforced_trace_policy(self):
        permissions = {
            server + "-id": tools for server, tools in manage.tools.items()
        }
        scope = {
            "mcp_servers": list(permissions),
            "mcp_tool_permissions": permissions,
            "agents": [],
        }
        base = {
            "agent_id": "agent-1",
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
        servers = [{"server_name": s, "url": u, "transport": "http", "server_id": s + "-id"}
                   for s, u in manage.endpoints.items()]

        for mode in ("drift", "accepted"):
            with self.subTest(mode=mode):
                keys = []
                patched = dict(base, created_by="another-user") if mode == "drift" else base

                def api(path, data=None, key=None, **kwargs):
                    if path == "/v1/mcp/server":
                        return servers
                    if path == "/v1/agents":
                        return []
                    if path == "/v1/agents/agent-1":
                        if kwargs.get("method") == "PATCH":
                            return patched
                        return base
                    if path == "/key/generate":
                        keys.append(data)
                        return dict(data, key="unused")
                    if path == "/mcp-rest/tools/list":
                        return {"tools": []}
                    self.fail(path)

                private = self.path / f"creds-{mode}"
                private.write_text("AGENT_ID=agent-1\nAGENT_KEY=old-key\n")
                with patch.object(manage, "api", api), patch.object(manage, "private", private, create=True):
                    with self.assertRaises(SystemExit):
                        manage.setup()
                    self.assertEqual(keys, [])
                    self.assertEqual(
                        private.read_text(), "AGENT_ID=agent-1\nAGENT_KEY=old-key\n"
                    )
