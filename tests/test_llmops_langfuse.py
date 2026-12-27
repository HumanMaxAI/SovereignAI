import asyncio
import base64
from io import BytesIO
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lf_export", ROOT / "llmops/routing/litellm/lf_export.py")
lf = importlib.util.module_from_spec(spec)
logger = MagicMock()
logger.CustomLogger = object
with patch.dict(sys.modules, {"litellm.integrations.custom_logger": logger}):
    spec.loader.exec_module(lf)


def span(payload):
    return payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]


def attributes(item):
    return {a["key"]: a["value"]["stringValue"] for a in item["attributes"]}


class LangfuseTest(unittest.TestCase):
    def test_404_distinguishes_route_and_ollama(self):
        env = {"MODEL_NAME": "chat", "INFERENCE_MODEL": "ollama_chat/local", "LITELLM_MASTER_KEY": "test"}
        with patch.dict(os.environ, env):
            req = MagicMock(return_value=(200, b'{"data":[]}'))
            self.assertIn("route missing", lf.diagnose_404(req))
            self.assertEqual(req.call_count, 1)
            for code, expected in [(404, "pull-chat"), (200, "present"), (503, "HTTP 503")]:
                req.side_effect = [(200, b'{"data":[{"id":"chat"}]}'), (code, b"")]
                self.assertIn(expected, lf.diagnose_404(req))
                req.assert_called_with("http://inference:11434", "/api/show", payload={"model": "local"})

    def test_export(self):
        now = datetime.now(timezone.utc)
        response = {"id": "private-id", "model": "local", "choices": ["private-output"],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 2}}
        with patch.object(lf, "api", return_value={}) as api:
            asyncio.run(lf.handler.async_log_success_event({"messages": ["private-input"]}, response, now, now))
            path, payload = api.call_args.args
            self.assertEqual(path, "otel/v1/traces")
            self.assertNotIn("private", json.dumps(payload))
            item = span(payload)
            self.assertEqual(item["traceId"], lf.trace_id(response))
            self.assertEqual(len(item["spanId"]), 16)
            self.assertEqual(attributes(item)["langfuse.observation.type"], "generation")
            self.assertEqual(json.loads(attributes(item)["langfuse.observation.usage_details"])["input"], 12)
            api.return_value = {"partialSuccess": {"rejectedSpans": "1"}}
            with self.assertLogs(level="WARNING"):
                asyncio.run(lf.handler.async_log_success_event({}, response, now, now))
            api.side_effect = TimeoutError("private-error")
            with self.assertLogs(level="WARNING") as logs:
                asyncio.run(lf.handler.async_log_failure_event({}, Exception("private"), now, now))
            self.assertNotIn("private", str(logs.output))
            self.assertEqual(span(api.call_args.args[1])["status"]["code"], 2)

    def test_ingestion_and_readback_http_contract(self):
        now = datetime.now(timezone.utc)
        response = {"id": "example", "model": "local", "usage": {"prompt_tokens": 8}}
        gateway = MagicMock()
        gateway.request.return_value = (200, json.dumps(response).encode())
        requests = []

        def transport(req, timeout):
            requests.append(req)
            if req.get_method() == "POST":
                return BytesIO(b"{}")
            item = span(json.loads(requests[0].data))
            attrs = attributes(item)
            observation = {"type": "GENERATION", "traceId": item["traceId"],
                           "model": attrs["langfuse.observation.model.name"],
                           "usageDetails": json.loads(attrs["langfuse.observation.usage_details"])}
            return BytesIO(json.dumps({"data": [observation]}).encode())

        env = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk",
               "MODEL_NAME": "local", "LITELLM_MASTER_KEY": "gateway-secret"}
        with patch.dict(os.environ, env), patch.dict(sys.modules, {"smoke": gateway}), \
                patch.object(lf.time, "sleep"), patch.object(lf, "build_opener") as opener, \
                patch("builtins.print"):
            opener.return_value.open.side_effect = transport
            asyncio.run(lf.handler.async_log_success_event({}, response, now, now))
            lf.smoke()
        post, get = requests
        base = "http://langfuse:3000/api/public/"
        self.assertEqual(post.full_url, base + "otel/v1/traces")
        trace = span(json.loads(post.data))
        self.assertEqual(get.full_url, base + "v2/observations?traceId=" + trace["traceId"] +
                         "&fields=core,basic,io,usage,model")
        for req in requests:
            self.assertEqual(req.get_header("Authorization"),
                             "Basic " + base64.b64encode(b"pk:sk").decode())
        self.assertNotIn(b"gateway-secret", post.data)

    def test_smoke_checks_readback_and_rejects_content(self):
        gateway = MagicMock()
        gateway.request.return_value = (200, b'{"id":"test"}')
        generation = {"type": "GENERATION", "model": "local", "usageDetails": {"input": 4},
                      "traceId": lf.trace_id({"id": "test"})}
        with patch.dict(sys.modules, {"smoke": gateway}), patch.object(lf.time, "sleep"), \
                patch.dict(os.environ, MODEL_NAME="local", LITELLM_MASTER_KEY="test"), \
                patch.object(lf, "api", return_value={"data": [generation]}) as api:
            with patch("builtins.print"):
                lf.smoke()
            self.assertIn(generation["traceId"], api.call_args.args[0])
            generation["output"] = "unexpected"
            with self.assertRaisesRegex(SystemExit, "Unexpected message"):
                lf.smoke()

    @unittest.skipUnless(shutil.which("docker"), "requires Docker Compose")
    def test_explicit_subnets(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env", LLMOPS_LANGFUSE="1",
                       LLMOPS_NETWORK_CIDR="10.239.240.0/24")
            stack = ROOT / "llmops/stack.sh"
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            for mode in ("opc", "enterprise"):
                for online in ("0", "1"):
                    env["LLMOPS_ONLINE"] = online
                    result = subprocess.check_output([stack, mode, "config", "--format", "json"], env=env)
                    nets = json.loads(result)["networks"]
                    blocks = {k: v["ipam"]["config"][0]["subnet"] for k, v in nets.items()}
                    self.assertEqual(len(set(blocks.values())), 8 + int(online))
                    self.assertEqual(blocks["lf-data"], "10.239.240.112/28")
                    self.assertTrue(nets["evaluation"]["internal"])
                    self.assertTrue(nets["lf-data"]["internal"])

    def test_cleanup_only_retired_project_volumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text("""#!/bin/sh
case "$2" in
    ls)
        echo 'test_lf-db lf-db'
        echo 'test_lf-v4-db lf-v4-db'
        echo 'other_lf-db lf-db'
        echo 'test_lf-v4-pg19 lf-v4-pg19'
        echo 'test_lf-v4-redis lf-v4-redis'
        echo 'test_postgres19-data postgres19-data'
        ;;
    rm) echo "$3" ;;
    *) exit 1 ;;
esac
""")
            docker.chmod(0o700)
            env = dict(os.environ, LLMOPS_PROJECT_NAME="test", PATH=tmp + ":" + os.environ["PATH"],
                       LLMOPS_ENV_FILE=str(ROOT / "deploy/compose/.env.example"))
            result = subprocess.check_output([ROOT / "llmops/stack.sh", "opc", "langfuse-cleanup"],
                                             env=env, text=True)
            self.assertEqual(result.splitlines(), ["test_lf-db", "test_lf-v4-db"])

    @unittest.skipUnless(shutil.which("docker"), "requires Docker Compose")
    def test_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env")
            def run(*args):
                return subprocess.check_output([ROOT / "llmops/stack.sh", *args], env=env)
            run("init-langfuse")
            base = Path(env["LLMOPS_ENV_FILE"])
            secrets = Path(str(base) + ".langfuse")
            original = secrets.read_bytes()
            base.unlink()
            run("init-langfuse")
            self.assertTrue(base.is_file())
            self.assertTrue(secrets.read_bytes() == original)
            before = base.read_bytes()
            run("init-langfuse")
            self.assertTrue(base.read_bytes() == before and secrets.read_bytes() == original)
            self.assertEqual(Path(tmp + "/test.env.langfuse").stat().st_mode & 0o777, 0o600)
            for mode in ("opc", "enterprise"):
                for enabled in (False, True):
                    env["LLMOPS_LANGFUSE"] = str(int(enabled))
                    config = json.loads(run(mode, "config", "--format", "json"))
                    services = config["services"]
                    routes = config["configs"]["routes"]["content"]
                    self.assertEqual("lf_export.handler" in routes, enabled)
                    self.assertIn("cache_policy.handler", routes)
                    self.assertIn("turn_off_message_logging: true", routes)
                    self.assertEqual("LANGFUSE_SECRET_KEY" in services["litellm"]["environment"], enabled)
                    self.assertEqual("langfuse" in services, enabled)
                    if enabled:
                        for sidecar, core in (("lf-db", "postgres"), ("lf-redis", "redis")):
                            self.assertEqual(services[sidecar]["image"], services[core]["image"])
                        versions = []
                        for name in ("langfuse", "lf-worker", "lf-clickhouse", "lf-redis"):
                            image = services[name]["image"]
                            self.assertRegex(image, r"^docker[.]io/[a-z-]+/[a-z-]+:[0-9.]+@sha256:[a-f0-9]{64}$")
                            if name in ("langfuse", "lf-worker"):
                                versions.append(image.split(":")[1].split("@")[0])
                        self.assertEqual(versions[0], versions[1])
                        lock = dict(
                            line.split("=", 1)
                            for line in (ROOT / "deploy/compose/images.lock.env").read_text().splitlines()
                            if line and not line.startswith("#")
                        )
                        self.assertEqual(services["langfuse"]["image"], lock["OFFICIAL_LANGFUSE_IMAGE"])
                        self.assertEqual(services["lf-worker"]["image"], lock["OFFICIAL_LANGFUSE_WORKER_IMAGE"])
                        self.assertEqual(services["lf-clickhouse"]["image"], lock["OFFICIAL_CLICKHOUSE_IMAGE"])
                        self.assertEqual(services["lf-redis"]["image"], lock["OFFICIAL_REDIS_IMAGE"])
                        self.assertEqual(services["lf-clickhouse"]["user"], "1001:1001")
                        self.assertEqual(services["lf-redis"]["user"], "999:999")
                        self.assertEqual(services["lf-db"]["volumes"][0]["target"], "/var/lib/postgresql")
                        self.assertEqual(services["langfuse"]["ports"][0]["host_ip"], "127.0.0.1")
                        self.assertRegex(
                            services["lf-minio"]["image"],
                            r"^cgr[.]dev/chainguard/minio@sha256:[a-f0-9]{64}$",
                        )
                        self.assertEqual(services["lf-minio"]["image"], lock["MINIO_IMAGE"])
                        self.assertEqual(services["lf-minio"].get("pull_policy"), "missing")
                        for name in ("lf-clickhouse", "lf-db", "lf-redis", "lf-minio", "lf-worker"):
                            self.assertFalse(services[name].get("ports"))
                        env["SOVEREIGNAI_IMAGES"] = "dhi"
                        dhi = json.loads(run(mode, "config", "--format", "json"))["services"]
                        self.assertEqual(dhi["langfuse"]["image"], lock["DHI_LANGFUSE_IMAGE"])
                        self.assertEqual(dhi["lf-worker"]["image"], lock["DHI_LANGFUSE_WORKER_IMAGE"])
                        self.assertEqual(dhi["lf-clickhouse"]["image"], lock["DHI_CLICKHOUSE_IMAGE"])
                        self.assertEqual(dhi["lf-redis"]["image"], lock["DHI_REDIS_IMAGE"])
                        self.assertEqual(dhi["lf-clickhouse"]["user"], "1001:1001")
                        self.assertEqual(dhi["lf-redis"]["user"], "65532:65532")
                        env.pop("SOVEREIGNAI_IMAGES")
