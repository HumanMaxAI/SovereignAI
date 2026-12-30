import asyncio
import base64
from io import BytesIO
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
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


def run_prompt_helper(script, env_file, key, values, extra_flags=()):
    """Run lf-set-secret.sh --prompt through a pty and return (rc, output)."""
    import pty
    import select
    import time
    pid, fd = pty.fork()
    if pid == 0:
        os.execv("/bin/sh", ["sh", str(script), str(env_file), key, "--prompt", *extra_flags])
    output = b""
    try:
        for value in values:
            time.sleep(0.2)
            while True:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if not ready:
                    break
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                output += chunk
            os.write(fd, value.encode() + b"\n")
        while True:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if not ready:
                break
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
    finally:
        try:
            _, status = os.waitpid(pid, 0)
        finally:
            os.close(fd)
    return os.waitstatus_to_exitcode(status), output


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

    def test_unknown_labels_and_usage_are_not_exported(self):
        now = datetime.now(timezone.utc)
        response = {"id": "private-id", "model": "private-model",
                    "usage": {"prompt_tokens": "private-value", "completion_tokens": -2}}
        with patch.dict(os.environ, {"MODEL_NAME": "local"}):
            data = lf.span_payload({"model": "private-request"}, response, now, now, False)
            self.assertNotIn("private", json.dumps(data))
            attrs = attributes(span(data))
            self.assertEqual(attrs["langfuse.observation.model.name"], "unknown")
            self.assertEqual(json.loads(attrs["langfuse.observation.usage_details"]), {"input": 0, "output": 0})
            data = lf.span_payload({"model": "local"}, response, now, now, False)
            self.assertEqual(attributes(span(data))["langfuse.observation.model.name"], "local")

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
                       LLMOPS_PROJECT_NAME="test-explicit-subnets",
                       LLMOPS_NETWORK_CIDR="10.239.240.0/24")
            stack = ROOT / "llmops/stack.sh"
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            for mode in ("opc", "enterprise"):
                for online in ("0", "1"):
                    env["LLMOPS_ONLINE"] = online
                    result = subprocess.check_output([stack, mode, "config", "--format", "json"], env=env)
                    nets = json.loads(result)["networks"]
                    blocks = {k: v["ipam"]["config"][0]["subnet"] for k, v in nets.items()}
                    self.assertEqual(len(set(blocks.values())), 9 + int(online))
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
            # docker info must succeed for the stack guard.
            docker.write_text(docker.read_text().replace(
                'case "$2" in', 'if [ "$1" = info ]; then exit 0; fi\ncase "$2" in'))
            docker.chmod(0o700)
            result = subprocess.check_output([ROOT / "llmops/stack.sh", "opc", "langfuse-cleanup"],
                                             env=env, text=True)
            self.assertEqual(result.splitlines(), ["test_lf-db", "test_lf-v4-db"])

    def test_secret_upgrade_adds_app_credentials_without_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env")
            stack = ROOT / "llmops/stack.sh"
            subprocess.check_call([stack, "init"], env=env, stdout=subprocess.DEVNULL)
            base = Path(env["LLMOPS_ENV_FILE"])
            secrets = Path(str(base) + ".langfuse")
            legacy = "".join(
                f"LF_{name}={index:064x}\n"
                for index, name in enumerate(
                    "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
                )
            )
            secrets.write_text(legacy)
            secrets.chmod(0o600)
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            upgraded = secrets.read_text()
            self.assertTrue(upgraded.startswith(legacy))
            added = [line for line in upgraded[len(legacy):].splitlines() if line]
            self.assertEqual(sorted(line.split("=", 1)[0] for line in added),
                             ["LF_DB_APP", "LF_S3_APP"])
            for line in added:
                self.assertRegex(line, r"^LF_(DB_APP|S3_APP)=[a-f0-9]{64}$")
                self.assertNotIn(line.split("=", 1)[1], legacy)
            self.assertEqual(secrets.stat().st_mode & 0o777, 0o600)
            before = secrets.read_bytes()
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            self.assertEqual(before, secrets.read_bytes())

    def test_init_langfuse_newline_missing_keys_permissions_and_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env")
            stack = ROOT / "llmops/stack.sh"
            subprocess.check_call([stack, "init"], env=env, stdout=subprocess.DEVNULL)
            secrets = Path(tmp) / "test.env.langfuse"
            names = "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
            ordered = "S3 DB REDIS CLICKHOUSE AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
            legacy = "# keep this comment\n" + "".join(
                f"LF_{name}={names.index(name) + 1:064x}\n" for name in ordered
            ).rstrip("\n")
            secrets.write_text(legacy)
            secrets.chmod(0o644)
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            upgraded = secrets.read_text()
            self.assertTrue(upgraded.startswith(legacy + "\n"))
            added = [line for line in upgraded[len(legacy) + 1:].splitlines() if line]
            self.assertEqual(sorted(line.split("=", 1)[0] for line in added),
                             ["LF_DB_APP", "LF_S3_APP"])
            for line in added:
                self.assertRegex(line, r"^LF_(DB_APP|S3_APP)=[a-f0-9]{64}$")
            self.assertIn("LF_SECRET=" + f"{names.index('SECRET') + 1:064x}\n", upgraded)
            self.assertTrue(upgraded.startswith("# keep this comment\n"))
            self.assertEqual(secrets.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()),
                             ["test.env", "test.env.langfuse"])
            # Complete 12-key file is byte-identical and permissions are tightened.
            before = secrets.read_bytes()
            secrets.chmod(0o644)
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            self.assertEqual(secrets.read_bytes(), before)
            self.assertEqual(secrets.stat().st_mode & 0o777, 0o600)
            # Missing required keys fail without generating replacements or rewriting.
            for missing in ("ENCRYPTION", "DB"):
                with self.subTest(missing=missing):
                    partial = "".join(
                        f"LF_{name}={names.index(name) + 1:064x}\n"
                        for name in names if name != missing
                    )
                    secrets.write_text(partial)
                    secrets.chmod(0o600)
                    result = subprocess.run([stack, "init-langfuse"], env=env,
                                            text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Missing required Langfuse credential(s)", result.stderr)
                    self.assertIn(f"LF_{missing}", result.stderr)
                    self.assertEqual(secrets.read_text(), partial)
                    self.assertNotIn("LF_DB_APP=", secrets.read_text())
                    self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()),
                                     ["test.env", "test.env.langfuse"])
            # W-9: init-langfuse refuses a symlinked .env.langfuse instead of
            # replacing the link with a regular file while the target keeps old
            # content.
            secrets.unlink()
            real = Path(tmp) / "real.env.langfuse"
            legacy_ten = "".join(
                f"LF_{name}={names.index(name) + 1:064x}\n" for name in names
            )
            real.write_text(legacy_ten)
            real.chmod(0o600)
            secrets.symlink_to(real.name)
            result = subprocess.run([stack, "init-langfuse"], env=env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Refusing to operate on a symlinked Langfuse environment file",
                          result.stderr)
            self.assertIn("no files were changed", result.stderr)
            self.assertTrue(secrets.is_symlink())
            self.assertEqual(real.read_text(), legacy_ten)
            self.assertNotIn("LF_DB_APP=", real.read_text())
            # A dangling symlink is refused and its target is not created.
            secrets.unlink()
            dangling = Path(tmp) / "dangling-target.env"
            secrets.symlink_to(dangling.name)
            result = subprocess.run([stack, "init-langfuse"], env=env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Refusing to operate on a symlinked Langfuse environment file",
                          result.stderr)
            self.assertTrue(secrets.is_symlink())
            self.assertFalse(dangling.exists())

    def test_legacy_langfuse_env_allows_stop_down_ps_and_documented_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "docker.log"
            docker = Path(tmp) / "docker"
            docker.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
exit 0
""")
            docker.chmod(0o700)
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env",
                       LLMOPS_PROJECT_NAME="legacy-test",
                       FAKE_LOG=str(log), PATH=tmp + ":" + os.environ["PATH"])
            stack = ROOT / "llmops/stack.sh"
            subprocess.check_call([stack, "init"], env=env, stdout=subprocess.DEVNULL)
            base = Path(env["LLMOPS_ENV_FILE"])
            secrets = Path(str(base) + ".langfuse")
            legacy = "".join(
                f"LF_{name}={index:064x}\n"
                for index, name in enumerate(
                    "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
                )
            )
            secrets.write_text(legacy)
            secrets.chmod(0o600)
            full_env = dict(env, LLMOPS_LANGFUSE="1")
            for args in (
                ["opc", "stop", "langfuse", "lf-worker", "lf-db", "lf-redis", "lf-minio", "lf-clickhouse"],
                ["opc", "down"],
                ["opc", "ps"],
            ):
                with self.subTest(args=args):
                    log.write_text("")
                    subprocess.check_call([stack, *args], env=full_env,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    calls = [line for line in log.read_text().splitlines()
                             if not line.startswith("info")]
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(calls[0].endswith(" " + " ".join(args[1:])), calls[0])
                    self.assertIn("--profile langfuse", calls[0])
                    self.assertIn(f"--env-file {secrets}", calls[0])
            log.write_text("")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run([stack, "opc", "up", "-d"], env=full_env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(
                [line for line in log.read_text().splitlines() if not line.startswith("info")],
                [],
            )
            # Documented upgrade order: back up env, init-langfuse, then stop and verify.
            subprocess.check_call([stack, "init-langfuse"], env=env, stdout=subprocess.DEVNULL)
            log.write_text("")
            subprocess.check_call(
                [stack, "opc", "stop", "langfuse", "lf-worker", "lf-db", "lf-db-init",
                 "lf-redis", "lf-minio", "lf-minio-init", "lf-clickhouse"],
                env=full_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            calls = [line for line in log.read_text().splitlines()
                     if not line.startswith("info")]
            self.assertEqual(len(calls), 1)
            self.assertIn(" stop langfuse lf-worker lf-db lf-db-init lf-redis lf-minio lf-minio-init lf-clickhouse", calls[0])
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            section = doc[doc.index("### 4.1 "):doc.index("### 4.2 ")]
            positions = [
                section.index("1. 记录项目名和当前提交，备份私有环境文件"),
                section.index("2. 生成缺失的应用凭据"),
                section.index("3. 用新版和当前环境文件停止全部 Langfuse 服务"),
                section.index("all Langfuse containers stopped"),
                section.index("4. 备份四个数据卷"),
            ]
            self.assertEqual(positions, sorted(positions))
            readme = (ROOT / "deploy/compose/README.md").read_text()
            block = readme[readme.index("To disable without deleting storage"):
                           readme.index("For a disposable live check")]
            self.assertLess(block.index("init-langfuse"), block.index("opc stop"))
            self.assertIn("opc ps", block)

    def test_backup_script_safety_verification_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log = tmp_path / "docker.log"
            docker = tmp_path / "docker"
            docker.write_text(f"""#!{sys.executable}
import io, json, os, sys, tarfile
args = sys.argv[1:]
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if not args:
    sys.exit(2)
if args[0] == "info":
    sys.exit(0)
if args[0] == "volume":
    allowed = os.environ.get("FAKE_VOLUMES", "").split(",")
    sys.exit(0 if len(args) > 2 and args[2] in allowed else 1)
if args[0] == "ps":
    volume = os.environ.get("FAKE_RUNNING_VOLUME", "")
    if volume and ("volume=" + volume) in args:
        print("unlabeled-container-id")
    sys.exit(0)
if args[0] == "run":
    if os.environ.get("FAKE_BAD_TAR") == "1":
        sys.stdout.write("not-a-tar")
        sys.exit(0)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"backup-test\\n"
        info = tarfile.TarInfo("marker.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    sys.stdout.buffer.write(buf.getvalue())
    sys.exit(0)
sys.exit(1)
""")
            docker.chmod(0o700)
            script = ROOT / "llmops/langfuse/lf-backup.sh"
            volumes = ",".join(f"proj_lf-v4-{v}" for v in ("pg19", "redis", "clickhouse", "minio"))
            base_env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"],
                            FAKE_VOLUMES=volumes, PROJECT="proj")
            target = tmp_path / "backups" / "run1"
            env = dict(base_env)
            env.pop("PROJECT")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script), str(target)], env=env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertFalse(target.exists())
            env = dict(base_env, PROJECT="proj", FAKE_VOLUMES=volumes.replace(",proj_lf-v4-minio", ""))
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script), str(target)], env=env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertFalse(target.exists())
            # A container using the volume without Compose labels still blocks backup (L-7).
            for volume in ("proj_lf-v4-minio", "proj_lf-v4-pg19"):
                with self.subTest(running_volume=volume):
                    env = dict(base_env, FAKE_RUNNING_VOLUME=volume)
                    result = subprocess.run(["sh", str(script), str(target)], env=env,
                                            text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Container(s) still running with volume " + volume,
                                  result.stderr)
                    self.assertFalse(target.exists())
            inside_repo = ROOT / "deploy/compose/.lf-backup-must-not-be-created"
            self.assertFalse(inside_repo.exists())
            result = subprocess.run(["sh", str(script), str(inside_repo)], env=base_env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("inside a git repository", result.stderr)
            self.assertFalse(inside_repo.exists())
            env = dict(base_env, FAKE_BAD_TAR="1")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script), str(target)], env=env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertFalse(target.exists())
            log.write_text("")
            result = subprocess.run(["sh", str(script), str(target)], env=base_env,
                                    text=True, capture_output=True, check=True)
            self.assertIn("Langfuse volumes backed up", result.stdout)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            self.assertEqual((target / "SHA256SUMS").stat().st_mode & 0o777, 0o600)
            sums = {}
            for line in (target / "SHA256SUMS").read_text().splitlines():
                digest, name = line.split("  ")
                sums[name] = digest
            self.assertEqual(set(sums), {f"proj_lf-v4-{v}.tgz" for v in
                                         ("pg19", "redis", "clickhouse", "minio")})
            import hashlib
            for name, digest in sums.items():
                archive = target / name
                self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
                self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
                with __import__("tarfile").open(archive, "r:gz") as tar:
                    self.assertIn("marker.txt", tar.getnames())
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            run_calls = [call for call in calls if call and call[0] == "run"]
            self.assertEqual(len(run_calls), 4)
            lock = dict(line.split("=", 1) for line in
                        (ROOT / "deploy/compose/images.lock.env").read_text().splitlines()
                        if line and not line.startswith("#"))
            for call in run_calls:
                self.assertIn(lock["POSTGRES_IMAGE"], call)
                self.assertNotIn("busybox", " ".join(call))
                self.assertIn("--network", call)
            before = {name: (target / name).read_bytes() for name in sums}
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script), str(target)], env=base_env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(before, {name: (target / name).read_bytes() for name in sums})

    def test_secret_rotation_helper_and_documented_backdoor_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.env.langfuse"
            original = "".join(
                f"LF_{name}={index:064x}\n"
                for index, name in enumerate(
                    "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET DB_APP S3_APP".split()
                )
            )
            path.write_text(original)
            path.chmod(0o644)
            helper = ROOT / "llmops/langfuse/lf-set-secret.sh"
            result = subprocess.run(["sh", str(helper), str(path), "LF_DB_APP", "--generate"],
                                    text=True, capture_output=True, check=True)
            self.assertNotRegex(result.stdout + result.stderr, r"[0-9a-f]{64}")
            updated = path.read_text()
            lines = updated.splitlines(keepends=True)
            old_lines = original.splitlines(keepends=True)
            self.assertEqual(len(lines), len(old_lines))
            for old, new in zip(old_lines, lines):
                if old.startswith("LF_DB_APP="):
                    self.assertNotEqual(old, new)
                    self.assertRegex(new, r"^LF_DB_APP=[0-9a-f]{64}\n$")
                else:
                    self.assertEqual(old, new)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()),
                             ["test.env.langfuse", "test.env.langfuse.lock"])
            before = path.read_bytes()
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(helper), str(path), "LF_MISSING", "--generate"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            missing = Path(tmp) / "missing.env"
            missing.write_text("LF_DB=abc\n")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(helper), str(missing), "LF_S3", "--generate"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            self.assertEqual(missing.read_text(), "LF_DB=abc\n")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(helper), str(path), "LF_S3", "--prompt"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=True)
            self.assertEqual(path.read_bytes(), before)
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            for expected in (
                "旧环境启用前必做",
                r"\password langfuse",
                "PSQL_HISTORY=/dev/null",
                "pg_event_trigger",
                "postgresql.auto.conf",
                "pg_extension",
                "pg_proc",
                "prosecdef",
                "pg_hba_file_rules",
                "pg_settings",
                "sourcefile",
                "GRANTED BY",
                "全新的四个数据卷",
                "不要只依赖这些盘点",
                "rolsuper",
                "lf-set-secret.sh deploy/compose/.env.langfuse LF_DB --prompt",
                "lf-set-secret.sh deploy/compose/.env.langfuse LF_S3 --generate",
                "MC_HOST_local=",
                "mc admin accesskey remove",
                "mc admin accesskey sts-revoke",
                "mc admin group ls local",
                "mc admin group info local",
                "mc admin group rm local",
                "mc admin user remove",
                "mc admin policy remove",
            ):
                self.assertIn(expected, doc)
            self.assertNotIn("mc alias set", doc)
            self.assertNotIn("ALTER ROLE langfuse PASSWORD", doc)
            # W-9: corrected MinIO replication inventory command and symlink policy.
            self.assertIn("mc replicate ls local/langfuse", doc)
            self.assertNotIn("admin replication status", doc)
            self.assertIn("遇到 `.env.langfuse` 是符号链接时会拒绝操作", doc)
            # W-9: LLMOPS_AGENT warning explains preset forcing at both warning sites.
            migration = (ROOT / "llmops/routing/litellm/MIGRATION-ROLLBACK.md").read_text()
            self.assertGreaterEqual(
                migration.count("`advanced`/`unified` force `LLMOPS_AGENT=1`"), 2)
            self.assertGreaterEqual(migration.count("`standard` also enables tools and sets `LLMOPS_AGENT=1`"), 2)
            self.assertIn("`advanced`/`unified` 强制开启 `LLMOPS_AGENT=1`", migration)
            self.assertIn("`standard` 选用工具时也会开启 `LLMOPS_AGENT=1`", migration)
            # 4.4.1 verifies old/new DB passwords from another container on lf-data.
            for expected in (
                "旧密码验证必须从 `lf-data` 网络上的另一个容器执行",
                '--network "${PROJECT}_lf-data"',
                "PGPASSWORD=\"$pw\" psql -X -w -h lf-db",
                "old LF_DB password rejected from lf-data network",
            ):
                self.assertIn(expected, doc)
            # Known issues / residual risks are explicit and not claimed eliminated.
            for expected in (
                "没有消除",
                "备份未加密且默认与环境文件备份同目录",
                "MinIO 外部登录/通知/桶复制等后门未自动验证",
                "langfuse_app` 仍可用其正常应用权限读取、修改、删除追踪数据",
                "PostgreSQL libxml2 漏洞仍未修复",
                "INT/TERM/HUP 信号也会清理本次创建的卷和恢复目录",
                "docker ps --filter volume=<卷名>",
            ):
                self.assertIn(expected, doc)
            images = (ROOT / "deploy/compose/IMAGES.md").read_text()
            self.assertIn("只有主库 `postgres` 显式设置 `POSTGRES_HOST_AUTH_METHOD=scram-sha-256`", images)
            self.assertIn("Langfuse `lf-db` 未设置该变量", images)
            self.assertIn("容器内本机 127.0.0.1/::1/本地 socket 为 trust", images)

    def test_set_secret_rejects_sensitive_keys_without_confirmation_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            helper = ROOT / "llmops/langfuse/lf-set-secret.sh"
            original = (
                "LF_DB=" + "1" * 64 + "\n"
                "LF_SALT=" + "2" * 64 + "\n"
                "LF_ENCRYPTION=" + "3" * 64 + "\n"
            )
            path = tmp_path / "test.env.langfuse"
            path.write_text(original)
            path.chmod(0o600)
            for key in ("LF_ENCRYPTION", "LF_SALT"):
                for mode in ("--generate", "--prompt"):
                    with self.subTest(key=key, mode=mode):
                        result = subprocess.run(
                            ["sh", str(helper), str(path), key, mode],
                            stdin=subprocess.DEVNULL, text=True, capture_output=True)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("--replace-encryption --confirm", result.stderr)
                        self.assertEqual(path.read_text(), original)
                        self.assertEqual(sorted(p.name for p in tmp_path.iterdir()),
                                         ["test.env.langfuse"])
            for key in ("LF_ENCRYPTION", "LF_SALT"):
                with self.subTest(key=key, confirmed=True):
                    path.write_text(original)
                    path.chmod(0o600)
                    result = subprocess.run(
                        ["sh", str(helper), str(path), key, "--generate",
                         "--replace-encryption", "--confirm"],
                        text=True, capture_output=True, check=True)
                    self.assertNotRegex(result.stdout + result.stderr, r"[0-9a-f]{64}")
                    updated = path.read_text()
                    self.assertNotEqual(updated, original)
                    old_line = next(line for line in original.splitlines()
                                    if line.startswith(key + "="))
                    new_line = next(line for line in updated.splitlines()
                                    if line.startswith(key + "="))
                    self.assertNotEqual(old_line, new_line)
                    self.assertRegex(new_line, r"^" + key + r"=[0-9a-f]{64}$")
                    backups = sorted(tmp_path.glob(path.name + ".bak-*"))
                    self.assertEqual(len(backups), 1)
                    self.assertRegex(backups[0].name, r"\.bak-[0-9]{8}T[0-9]{6}Z$")
                    self.assertEqual(backups[0].read_text(), original)
                    self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    backups[0].unlink()
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            self.assertIn("--replace-encryption --confirm", doc)
            self.assertIn("使旧加密数据不可解", doc)
            self.assertIn("A-Za-z0-9._~-", doc)

    def test_set_secret_prompt_rejects_compose_expansion_characters(self):
        helper = ROOT / "llmops/langfuse/lf-set-secret.sh"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.env.langfuse"
            original = "LF_DB=" + "a" * 64 + "\n"
            path.write_text(original)
            path.chmod(0o600)
            for value in ("Pa$word x#1", "bad value", "hash#value", "dollar$value"):
                with self.subTest(value=value):
                    rc, output = run_prompt_helper(helper, path, "LF_DB", (value, value))
                    self.assertNotEqual(rc, 0)
                    self.assertNotIn(value.encode(), output)
                    self.assertEqual(path.read_text(), original)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            # A value restricted to the allowed alphabet succeeds without printing it.
            rc, output = run_prompt_helper(helper, path, "LF_DB", ("Good.Value_~-1", "Good.Value_~-1"))
            self.assertEqual(rc, 0, output)
            self.assertNotIn(b"Good.Value_~-1", output)
            updated = path.read_text()
            self.assertIn("LF_DB=Good.Value_~-1\n", updated)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_set_secret_concurrent_updates_and_symlink_target(self):
        helper = ROOT / "llmops/langfuse/lf-set-secret.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            path = tmp_path / "test.env.langfuse"
            names = ("DB", "S3", "REDIS", "AUTH")
            path.write_text("".join(f"LF_{name}={'0' * 64}\n" for name in names))
            path.chmod(0o600)
            procs = [
                subprocess.Popen(["sh", str(helper), str(path), f"LF_{name}", "--generate"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for name in names
            ]
            for proc in procs:
                out, err = proc.communicate(timeout=40)
                self.assertEqual(proc.returncode, 0, out + err)
                self.assertNotRegex(out + err, r"[0-9a-f]{64}")
            updated = dict(line.split("=", 1) for line in path.read_text().splitlines())
            for name in names:
                self.assertRegex(updated[f"LF_{name}"], r"^[0-9a-f]{64}$")
                self.assertNotEqual(updated[f"LF_{name}"], "0" * 64)
            self.assertEqual(sorted(p.name for p in tmp_path.iterdir()),
                             ["test.env.langfuse", "test.env.langfuse.lock"])
            lock_file = tmp_path / "test.env.langfuse.lock"
            self.assertTrue(lock_file.is_file())
            self.assertEqual(lock_file.stat().st_mode & 0o777, 0o600)

            # Symlink env file: update the real target and keep the symlink.
            real = tmp_path / "real.env"
            real.write_text("LF_DB=" + "b" * 64 + "\n")
            real.chmod(0o600)
            link = tmp_path / "linked.env"
            link.symlink_to(real.name)
            result = subprocess.run(["sh", str(helper), str(link), "LF_DB", "--generate"],
                                    text=True, capture_output=True, check=True)
            self.assertNotRegex(result.stdout + result.stderr, r"[0-9a-f]{64}")
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), real.resolve())
            self.assertRegex(real.read_text(), r"^LF_DB=[0-9a-f]{64}\n$")
            self.assertRegex(link.read_text(), r"^LF_DB=[0-9a-f]{64}\n$")
            self.assertEqual(real.stat().st_mode & 0o777, 0o600)

    def test_set_secret_lock_autorelease_signals_and_stale_lock_recovery(self):
        import signal
        import pty
        import select
        import time

        helper = ROOT / "llmops/langfuse/lf-set-secret.sh"
        source = helper.read_text()
        self.assertIn("fcntl.flock", source)
        self.assertNotIn("os.mkdir(lock", source)
        self.assertNotIn("os.rmdir(lock)", source)
        self.assertIn("stale directory", source)
        self.assertIn("remove this lock directory", source)
        self.assertIn("Timed out waiting for environment file lock", source)
        self.assertIn("remove the lock file", source)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            path = tmp_path / "test.env.langfuse"
            original = "LF_DB=" + "a" * 64 + "\n"
            lock_file = tmp_path / "test.env.langfuse.lock"

            def wait_prompt(pid, fd):
                output = b""
                deadline = time.time() + 15
                while time.time() < deadline:
                    ready, _, _ = select.select([fd], [], [], 0.1)
                    if ready:
                        try:
                            chunk = os.read(fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        output += chunk
                        if b"New LF_DB value:" in output:
                            return output
                return output

            # TERM/HUP/KILL during the hidden password prompt must not leave a
            # stale lock: the kernel releases flock when the process dies and the
            # next --generate succeeds immediately without deleting anything.
            for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGKILL):
                with self.subTest(signal=sig):
                    path.write_text(original)
                    path.chmod(0o600)
                    pid, fd = pty.fork()
                    if pid == 0:
                        os.execv("/bin/sh", ["sh", str(helper), str(path), "LF_DB", "--prompt"])
                    try:
                        output = wait_prompt(pid, fd)
                        self.assertIn(b"New LF_DB value:", output)
                        os.kill(pid, sig)
                        _, status = os.waitpid(pid, 0)
                        self.assertFalse(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0)
                    finally:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    result = subprocess.run(
                        ["sh", str(helper), str(path), "LF_DB", "--generate"],
                        text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertRegex(path.read_text(), r"^LF_DB=[0-9a-f]{64}\n$")
                    self.assertTrue(lock_file.is_file())
                    self.assertFalse(lock_file.is_dir())
                    self.assertEqual(lock_file.stat().st_mode & 0o777, 0o600)

            # A lock directory left by an older version is reported clearly with
            # instructions to confirm no other process then remove it; the env
            # file stays unchanged until the operator removes it.
            lock_file.unlink()
            lock_file.mkdir(0o700)
            path.write_text(original)
            path.chmod(0o600)
            result = subprocess.run(
                ["sh", str(helper), str(path), "LF_DB", "--generate"],
                text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("stale directory", result.stderr)
            self.assertIn("Confirm no other lf-set-secret.sh or init-langfuse process", result.stderr)
            self.assertIn("remove this lock directory", result.stderr)
            self.assertEqual(path.read_text(), original)
            lock_file.rmdir()
            subprocess.run(["sh", str(helper), str(path), "LF_DB", "--generate"],
                           text=True, capture_output=True, check=True, timeout=5)

            # A live holder of the flock makes other runs time out with clear
            # guidance; killing the holder releases the lock automatically.
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 "import fcntl, os, sys, time\n"
                 "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
                 "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                 "print('locked', flush=True)\n"
                 "time.sleep(30)\n", str(lock_file)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                before = path.read_text()
                result = subprocess.run(
                    ["sh", str(helper), str(path), "LF_DB", "--generate"],
                    env=dict(os.environ, LF_SET_SECRET_LOCK_TIMEOUT="1"),
                    text=True, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Timed out waiting for environment file lock", result.stderr)
                self.assertIn("remove the lock file", result.stderr)
                self.assertEqual(path.read_text(), before)
            finally:
                holder.terminate()
                holder.wait(timeout=10)
                holder.stdout.close()
                holder.stderr.close()
            result = subprocess.run(
                ["sh", str(helper), str(path), "LF_DB", "--generate"],
                env=dict(os.environ, LF_SET_SECRET_LOCK_TIMEOUT="1"),
                text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(path.read_text(), r"^LF_DB=[0-9a-f]{64}\n$")

        doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
        self.assertIn("flock", doc)
        self.assertIn("旧版本遗留的 `<env>.lock` 目录", doc)
        self.assertIn("确认没有其他 `lf-set-secret.sh`/`init-langfuse` 进程在运行", doc)

    def test_clickhouse_init_script_contract_and_docs(self):
        script = ROOT / "llmops/langfuse/lf-clickhouse-init.sh"
        source = script.read_text()
        self.assertNotIn("set -x", source)
        self.assertNotIn("DROP USER", source)
        self.assertIn(
            "CREATE USER IF NOT EXISTS ${APP_USER} IDENTIFIED WITH sha256_password BY '${APP_PW}';",
            source,
        )
        self.assertIn(
            "ALTER USER ${APP_USER} IDENTIFIED WITH sha256_password BY '${APP_PW}';",
            source,
        )
        self.assertIn("REVOKE ALL ON *.* FROM ${APP_USER};", source)
        self.assertIn(
            "GRANT SELECT, INSERT, ALTER TABLE, CREATE TABLE, CREATE VIEW, "
            "DROP TABLE, DROP VIEW ON default.* TO ${APP_USER};",
            source,
        )
        self.assertIn("GRANT SELECT ON system.parts TO ${APP_USER};", source)
        self.assertNotIn("GRANT ALL", source)
        self.assertNotIn("GRANT ... ON *.*", source)
        self.assertNotIn("ACCESS MANAGEMENT", source)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            args_log = tmp_path / "args.log"
            sql_log = tmp_path / "sql.sql"
            fake = tmp_path / "clickhouse-client"
            fake.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "{args_log}"
cat > "{sql_log}"
""")
            fake.chmod(0o700)
            env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"],
                       LF_CLICKHOUSE_APP_USER="langfuse_app",
                       LF_CLICKHOUSE_APP_PASSWORD="clickhouse-test-secret")
            result = subprocess.run(["sh", str(script)], env=env, text=True,
                                    capture_output=True, check=True)
            self.assertNotIn("clickhouse-test-secret", result.stdout + result.stderr)
            args = args_log.read_text()
            self.assertNotIn("clickhouse-test-secret", args)
            self.assertNotIn("--password", args)
            sql = sql_log.read_text()
            self.assertNotIn("DROP USER", sql)
            self.assertIn(
                "CREATE USER IF NOT EXISTS langfuse_app IDENTIFIED WITH sha256_password BY 'clickhouse-test-secret';",
                sql,
            )
            self.assertIn(
                "ALTER USER langfuse_app IDENTIFIED WITH sha256_password BY 'clickhouse-test-secret';",
                sql,
            )
            self.assertIn("REVOKE ALL ON *.* FROM langfuse_app;", sql)
            self.assertIn(
                "GRANT SELECT, INSERT, ALTER TABLE, CREATE TABLE, CREATE VIEW, "
                "DROP TABLE, DROP VIEW ON default.* TO langfuse_app;",
                sql,
            )
            self.assertIn("GRANT SELECT ON system.parts TO langfuse_app;", sql)
            self.assertNotIn("CREATE DATABASE", sql)
            self.assertNotIn("GRANT ALL", sql)
            self.assertNotIn("GRANT SELECT, INSERT, ALTER TABLE, CREATE TABLE, "
                             "CREATE VIEW, DROP TABLE, DROP VIEW ON *.*", sql)
            self.assertLess(sql.index("CREATE USER IF NOT EXISTS"), sql.index("ALTER USER"))
            self.assertLess(sql.index("ALTER USER"), sql.index("REVOKE ALL ON *.*"))
            self.assertLess(sql.index("REVOKE ALL ON *.*"), sql.index("GRANT SELECT"))
            self.assertLess(sql.index("GRANT SELECT, INSERT"), sql.index("GRANT SELECT ON system.parts"))
            self.assertNotIn("GRANT SELECT ON system.* TO", sql)
            self.assertNotIn("ON system.parts TO langfuse_app", sql.replace(
                "GRANT SELECT ON system.parts TO langfuse_app;", ""))
            for bad in ("bad'secret", "bad secret"):
                sql_log.unlink(missing_ok=True)
                bad_env = dict(env, LF_CLICKHOUSE_APP_PASSWORD=bad)
                result = subprocess.run(["sh", str(script)], env=bad_env,
                                        text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(bad, result.stdout + result.stderr)
                self.assertFalse(sql_log.exists())
            no_pw = dict(env)
            no_pw.pop("LF_CLICKHOUSE_APP_PASSWORD")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script)], env=no_pw, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Health check uses the restricted application account via env vars,
            # never placing the password in argv.
            health = ROOT / "llmops/langfuse/lf-clickhouse-healthcheck.sh"
            health_log = tmp_path / "health.log"
            health_env = tmp_path / "health.env"
            fake_client = tmp_path / "clickhouse-client"
            fake_client.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" > "{health_log}"
printf 'user=%s pass=%s\\n' "${{CLICKHOUSE_USER:-}}" "${{CLICKHOUSE_PASSWORD:-}}" > "{health_env}"
""")
            fake_client.chmod(0o700)
            health_run = dict(env)
            result = subprocess.run(["sh", str(health)], env=health_run,
                                    text=True, capture_output=True, check=True)
            self.assertNotIn("clickhouse-test-secret", result.stdout + result.stderr)
            self.assertNotIn("clickhouse-test-secret", health_log.read_text())
            self.assertEqual(health_env.read_text(),
                             "user=langfuse_app pass=clickhouse-test-secret\n")
            # The custom entrypoint generates the admin password at runtime and
            # never passes it on argv; the Compose users file removes default.
            entry = (ROOT / "llmops/langfuse/lf-clickhouse-entrypoint.sh").read_text()
            self.assertIn("LF_CLICKHOUSE_ADMIN_PASSWORD", entry)
            self.assertIn("/tmp/lf-clickhouse-admin-password", entry)
            self.assertIn("langfuse_admin", entry)
            self.assertIn('from_env="LF_CLICKHOUSE_ADMIN_PASSWORD"',
                          (ROOT / "deploy/compose/compose.yaml").read_text())
            self.assertIn('<default remove="remove">',
                          (ROOT / "deploy/compose/compose.yaml").read_text())
            self.assertNotIn("--password", entry)
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            self.assertIn("### 3.2 ClickHouse 账号设计（G-1 / F-9 / LF-N4）", doc)
            self.assertIn("CLICKHOUSE_USER=langfuse_app", doc)
            self.assertIn("ALTER TABLE, CREATE TABLE, CREATE VIEW, DROP TABLE, DROP VIEW", doc)
            self.assertIn("SELECT ON system.parts", doc)
            self.assertIn("旧式 `/api/public/ingestion` 在 Langfuse 4.101.0 默认 `events_only` 模式下不接受", doc)
            self.assertIn("LANGFUSE_MIGRATION_V4_WRITE_MODE=dual", doc)
            self.assertIn("successes:[]", doc)
            self.assertIn("score-create", doc)
            self.assertIn("排查 ingestion 不能只看 HTTP 207", doc)
            self.assertIn("langfuse_admin", doc)
            self.assertIn("CREATE USER IF NOT EXISTS", doc)
            self.assertIn("ALTER USER", doc)
            self.assertIn("REVOKE ALL ON *.*", doc)
            self.assertNotIn("DROP USER IF EXISTS` 后重建 `langfuse_app`", doc)
            self.assertIn("#### 4.4.4 检查 ClickHouse 多余用户和可疑表引擎", doc)
            self.assertIn("SHOW USERS", doc)
            self.assertIn("system.tables", doc)
            self.assertIn("ENGINE=URL('http://127.0.0.1:8123/...')", doc)
            # W-6: views/materialized views/SQL functions inventories and baseline.
            self.assertIn("AND engine IN ('View', 'MaterializedView', 'LiveView')", doc)
            for name in ("analytics_traces", "analytics_observations", "analytics_scores",
                         "billable_events_observations_mv", "billable_events_scores_mv",
                         "billable_events_topic_facet_summaries_mv",
                         "billable_events_traces_mv", "events_core_mv",
                         "topic_assignments_by_trace_mv"):
                self.assertIn(name, doc)
            self.assertIn("system.functions WHERE origin = 'SQLUserDefined'", doc)
            self.assertIn("origin != 'System'", doc)
            self.assertIn("ExecutableUserDefined", doc)
            self.assertIn("WasmUserDefined", doc)
            self.assertIn("DEFINER", doc)
            # W-9: ClickHouse management password in preprocessed_configs users.xml
            # and corrected default-user wording.
            self.assertIn("/var/lib/clickhouse/preprocessed_configs/users.xml", doc)
            self.assertIn("权限 0640，属主 `clickhouse`", doc)
            self.assertIn("密码每次容器启动都会重新生成", doc)
            self.assertNotIn("`default` 仅本机", doc)
            self.assertIn("`default` 用户已移除", doc)

    def test_restore_script_verification_fresh_volumes_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            import hashlib
            import tarfile
            backup = tmp_path / "volumes-backup"
            backup.mkdir(mode=0o700)
            project = "origproj"
            archives = {}
            for volume in ("lf-v4-pg19", "lf-v4-redis", "lf-v4-clickhouse", "lf-v4-minio"):
                name = f"{project}_{volume}.tgz"
                archive = backup / name
                with tarfile.open(archive, "w:gz") as tar:
                    data = f"restored-{volume}\n".encode()
                    info = tarfile.TarInfo("marker.txt")
                    info.size = len(data)
                    tar.addfile(info, BytesIO(data))
                archives[name] = hashlib.sha256(archive.read_bytes()).hexdigest()
            (backup / "SHA256SUMS").write_text(
                "".join(f"{digest}  {name}\n" for name, digest in sorted(archives.items()))
            )
            old_env = tmp_path / "old.env.langfuse"
            legacy = "".join(
                f"LF_{name}=secret-{name.lower()}-value\n"
                for name in "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
            )
            old_env.write_text(legacy)
            old_env.chmod(0o600)
            base_env = tmp_path / "base.env"
            base_env.write_text("LITELLM_PORT=4000\nREDIS_PASSWORD=base-secret\n")
            base_env.chmod(0o600)
            state = tmp_path / "volumes.state"
            log = tmp_path / "docker.log"
            docker = tmp_path / "docker"
            docker.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys
args = sys.argv[1:]
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
state = pathlib.Path({str(state)!r})
volumes = json.loads(state.read_text()) if state.exists() else {{}}
def save():
    state.write_text(json.dumps(volumes))
if not args:
    sys.exit(2)
if args[0] == "info":
    sys.exit(0)
if args[0] == "ps":
    sys.exit(0)
if args[0] == "volume":
    if args[1] == "inspect":
        if "--format" in args:
            vol = args[-1]
            if vol not in volumes:
                sys.exit(1)
            label = [arg.split("=", 1)[1] for arg in volumes[vol]
                     if arg.startswith("com.sovereignai.restore.run=")]
            print(label[0] if label else "")
            sys.exit(0)
        sys.exit(0 if args[2] in volumes else 1)
    if args[1] == "create":
        name = args[-1]
        labels = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--label"]
        if os.environ.get("FAKE_CONFLICT_VOLUME") == name:
            labels = [label for label in labels
                      if not label.startswith("com.sovereignai.restore.run=")]
            labels.append("com.sovereignai.restore.run=foreign-run")
        volumes[name] = labels
        save()
        sys.exit(0)
    if args[1] == "rm":
        volumes.pop(args[2], None)
        save()
        sys.exit(0)
    sys.exit(2)
if args[0] == "run":
    sys.exit(0)
sys.exit(2)
""")
            docker.chmod(0o700)
            script = ROOT / "llmops/langfuse/lf-restore.sh"
            env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"],
                       PROJECT=project, LLMOPS_ENV_FILE=str(base_env))
            restore_dir = tmp_path / "restored-env"
            result = subprocess.run(
                ["sh", str(script), "newproj", str(backup), str(old_env), str(restore_dir)],
                env=env, text=True, capture_output=True, check=True)
            self.assertNotIn("secret-db-value", result.stdout + result.stderr)
            self.assertNotIn("secret-s3-value", result.stdout + result.stderr)
            self.assertEqual(restore_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual((restore_dir / ".env.langfuse").stat().st_mode & 0o777, 0o600)
            self.assertEqual((restore_dir / ".env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((restore_dir / ".env.langfuse").read_text(), legacy)
            self.assertEqual((restore_dir / ".env").read_text(), base_env.read_text())
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            creates = [call for call in calls if call[:2] == ["volume", "create"]]
            self.assertEqual(len(creates), 4)
            for call, volume in zip(creates, ("lf-v4-pg19", "lf-v4-redis", "lf-v4-clickhouse", "lf-v4-minio")):
                self.assertIn(f"com.docker.compose.project=newproj", call)
                self.assertIn(f"com.docker.compose.volume={volume}", call)
                self.assertEqual(call[-1], f"newproj_{volume}")
            runs = [call for call in calls if call and call[0] == "run"]
            self.assertEqual(len(runs), 4)
            lock = dict(line.split("=", 1) for line in
                        (ROOT / "deploy/compose/images.lock.env").read_text().splitlines()
                        if line and not line.startswith("#"))
            backup_abs = backup.resolve()
            for call, volume in zip(runs, ("lf-v4-pg19", "lf-v4-redis", "lf-v4-clickhouse", "lf-v4-minio")):
                self.assertIn(lock["POSTGRES_IMAGE"], call)
                self.assertIn(f"newproj_{volume}:/dst", call)
                self.assertIn(f"{backup_abs}:/backup:ro", call)
                self.assertIn(f"/backup/{project}_{volume}.tgz", call)
                self.assertIn("-xzf", call)
            all_call_text = " ".join(" ".join(call) for call in calls)
            self.assertFalse(any(call[-1].startswith(f"{project}_") for call in creates))
            self.assertNotIn(f"{project}_lf-v4-pg19:/dst", all_call_text)
            self.assertFalse(any(call[1:2] == ["rm"] for call in calls if call))
            # Refuses to reuse a target project whose volumes now exist.
            log.write_text("")
            result = subprocess.run(
                ["sh", str(script), "newproj", str(backup), str(old_env), str(tmp_path / "restored2")],
                env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("already exists", result.stderr)
            self.assertFalse((tmp_path / "restored2").exists())
            calls2 = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertFalse(any(call[:2] == ["volume", "create"] for call in calls2))
            self.assertFalse(any(call[:1] == ["run"] for call in calls2))
            # Same project name is rejected.
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(
                    ["sh", str(script), project, str(backup), str(old_env), str(tmp_path / "restored3")],
                    env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertFalse((tmp_path / "restored3").exists())
            # Corrupt checksum fails before creating volumes or env directory.
            bad = tmp_path / "bad-backup"
            shutil.copytree(backup, bad)
            (bad / f"{project}_lf-v4-minio.tgz").write_bytes(b"corrupt")
            log.write_text("")
            result = subprocess.run(
                ["sh", str(script), "newproj2", str(bad), str(old_env), str(tmp_path / "restored4")],
                env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((tmp_path / "restored4").exists())
            self.assertEqual(log.read_text(), "")
            # Missing old key fails before touching Docker.
            bad_env = tmp_path / "bad.env.langfuse"
            bad_env.write_text(legacy.replace("LF_ENCRYPTION=secret-encryption-value\n", ""))
            bad_env.chmod(0o600)
            result = subprocess.run(
                ["sh", str(script), "newproj3", str(backup), str(bad_env), str(tmp_path / "restored5")],
                env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LF_ENCRYPTION", result.stderr)
            self.assertFalse((tmp_path / "restored5").exists())
            # Restore directory inside the git repo is refused.
            inside_repo = ROOT / "deploy/compose/.lf-restore-inside-repo"
            result = subprocess.run(
                ["sh", str(script), "newproj4", str(backup), str(old_env), str(inside_repo)],
                env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("inside a git repository", result.stderr)
            self.assertFalse(inside_repo.exists())
            # Concurrent same-project restore: foreign label on a volume is detected;
            # only volumes created and verified by this run are removed on failure.
            log.write_text("")
            conflict_dir = tmp_path / "restored-conflict"
            result = subprocess.run(
                ["sh", str(script), "newproj5", str(backup), str(old_env), str(conflict_dir)],
                env=dict(env, FAKE_CONFLICT_VOLUME="newproj5_lf-v4-redis"),
                text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("concurrent restore conflict", result.stderr)
            self.assertFalse(conflict_dir.exists())
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            rm_calls = [call for call in calls if call[:2] == ["volume", "rm"]]
            self.assertEqual([call[2] for call in rm_calls], ["newproj5_lf-v4-pg19"])
            self.assertFalse(any(call[:1] == ["run"] for call in calls))
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            for expected in (
                "### 4.5 回滚步骤（完整命令与核对）",
                "lf-restore.sh",
                "sha256sum -c SHA256SUMS",
                "tar tzf",
                "all Langfuse containers stopped for ${PROJECT}",
                "LLMOPS_PROJECT_NAME=\"$NEW_PROJECT\"",
                "git archive \"$OLD_COMMIT\"",
                "旧配置未加固",
                "保留且不覆盖原项目卷",
                "prompt readable:",
                "web login ok:",
                "### 5.1 旧数据卷升级、备份与回滚结果",
            ):
                self.assertIn(expected, doc)

    def test_repo_path_check_uses_real_files_for_case_and_symlinks(self):
        """L-8: paths inside a git repo are refused even with case differences."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "GitRepo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            backup = ROOT / "llmops/langfuse/lf-backup.sh"
            restore = ROOT / "llmops/langfuse/lf-restore.sh"
            base_env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"], PROJECT="proj")
            targets = [repo / "direct-backup"]
            if (tmp_path / "gitrepo").exists():
                targets.append(tmp_path / "gitrepo" / "case-backup")
            for target in targets:
                with self.subTest(kind="backup", target=str(target)):
                    result = subprocess.run(["sh", str(backup), str(target)], env=base_env,
                                            text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("inside a git repository", result.stderr)
                    self.assertFalse(target.exists())
            dummy_backup = tmp_path / "backup"
            dummy_backup.mkdir()
            old_env = tmp_path / "old.env"
            old_env.write_text("LF_DB=x\n")
            base_file = tmp_path / "base.env"
            base_file.write_text("X=1\n")
            restore_env = dict(base_env, LLMOPS_ENV_FILE=str(base_file))
            restore_targets = [repo / "direct-restore"]
            if (tmp_path / "gitrepo").exists():
                restore_targets.append(tmp_path / "gitrepo" / "case-restore")
            for target in restore_targets:
                with self.subTest(kind="restore", target=str(target)):
                    result = subprocess.run(
                        ["sh", str(restore), "newproj", str(dummy_backup),
                         str(old_env), str(target)],
                        env=restore_env, text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("inside a git repository", result.stderr)
                    self.assertFalse(target.exists())

    def test_backup_and_restore_cleanup_on_signals_in_sh_and_dash(self):
        """L-2: INT/TERM/HUP clean partial backup directories and restored volumes."""
        import hashlib
        import json
        import signal
        import tarfile
        import time
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log = tmp_path / "docker.log"
            state = tmp_path / "volumes.json"
            docker = bin_dir / "docker"
            docker.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys, time
args = sys.argv[1:]
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if not args:
    sys.exit(2)
if args[0] in ("info", "ps"):
    sys.exit(0)
state = pathlib.Path({str(state)!r})
volumes = json.loads(state.read_text()) if state.exists() else {{}}
if args[0] == "volume":
    if args[1] == "inspect":
        if "--format" in args:
            vol = args[-1]
            if vol not in volumes:
                sys.exit(1)
            labels = [arg.split("=", 1)[1] for arg in volumes[vol]
                      if arg.startswith("com.sovereignai.restore.run=")]
            print(labels[0] if labels else "")
            sys.exit(0)
        if os.environ.get("FAKE_ALL_VOLUMES") == "1":
            sys.exit(0)
        sys.exit(0 if args[2] in volumes else 1)
    if args[1] == "create":
        name = args[-1]
        volumes[name] = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--label"]
        state.write_text(json.dumps(volumes))
        sys.exit(0)
    if args[1] == "rm":
        volumes.pop(args[2], None)
        state.write_text(json.dumps(volumes))
        sys.exit(0)
    sys.exit(2)
if args[0] == "run":
    time.sleep(30)
    sys.exit(0)
sys.exit(1)
""")
            docker.chmod(0o700)
            base_restore_env = dict(os.environ,
                                    PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                                    PROJECT="sigproj")
            backup_env = dict(base_restore_env, FAKE_ALL_VOLUMES="1")

            def wait_for_run(timeout=5.0):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if log.exists():
                        for line in log.read_text().splitlines():
                            try:
                                if json.loads(line)[:1] == ["run"]:
                                    return True
                            except ValueError:
                                pass
                    time.sleep(0.05)
                return False

            backup_script = ROOT / "llmops/langfuse/lf-backup.sh"
            for shell in ("/bin/sh", "/bin/dash"):
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    with self.subTest(script="backup", shell=shell, signal=sig.name):
                        target = tmp_path / f"bk-{Path(shell).name}-{sig.name}"
                        log.write_text("")
                        proc = subprocess.Popen(
                            [shell, str(backup_script), str(target)],
                            env=backup_env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, preexec_fn=os.setsid)
                        self.assertTrue(wait_for_run(), "backup never started docker run")
                        os.killpg(proc.pid, sig)
                        out, err = proc.communicate(timeout=15)
                        self.assertNotEqual(proc.returncode, 0, (shell, sig.name, out, err))
                        self.assertFalse(target.exists(),
                                         f"{shell} {sig.name} left backup dir: {err!r}")
                        self.assertNotIn(b"backed up", out)

            backup_dir = tmp_path / "good"
            backup_dir.mkdir(mode=0o700)
            digests = {}
            for volume in ("lf-v4-pg19", "lf-v4-redis", "lf-v4-clickhouse", "lf-v4-minio"):
                name = f"sigproj_{volume}.tgz"
                archive = backup_dir / name
                with tarfile.open(archive, "w:gz") as tar:
                    data = b"signal-test\n"
                    info = tarfile.TarInfo("marker.txt")
                    info.size = len(data)
                    tar.addfile(info, BytesIO(data))
                digests[name] = hashlib.sha256(archive.read_bytes()).hexdigest()
            (backup_dir / "SHA256SUMS").write_text(
                "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())))
            old_env = tmp_path / "old.env"
            old_env.write_text("".join(
                f"LF_{name}=value-{name}\n"
                for name in "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()))
            old_env.chmod(0o600)
            base_env = tmp_path / "base.env"
            base_env.write_text("LLMOPS_TEST=1\n")
            base_env.chmod(0o600)
            restore_script = ROOT / "llmops/langfuse/lf-restore.sh"
            restore_env = dict(base_restore_env, LLMOPS_ENV_FILE=str(base_env))
            for shell in ("/bin/sh", "/bin/dash"):
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    with self.subTest(script="restore", shell=shell, signal=sig.name):
                        restore_dir = tmp_path / f"rd-{Path(shell).name}-{sig.name}"
                        new_project = f"sigrestore-{Path(shell).name}-{sig.name.lower()}"
                        log.write_text("")
                        state.unlink(missing_ok=True)
                        proc = subprocess.Popen(
                            [shell, str(restore_script), new_project, str(backup_dir),
                             str(old_env), str(restore_dir)],
                            env=restore_env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, preexec_fn=os.setsid)
                        self.assertTrue(wait_for_run(), "restore never started docker run")
                        os.killpg(proc.pid, sig)
                        out, err = proc.communicate(timeout=15)
                        self.assertNotEqual(proc.returncode, 0, (shell, sig.name, out, err))
                        self.assertFalse(restore_dir.exists(),
                                         f"{shell} {sig.name} left restore dir: {err!r}")
                        calls = [json.loads(line) for line in log.read_text().splitlines()]
                        rm_calls = [call[2] for call in calls
                                    if call[:2] == ["volume", "rm"]]
                        self.assertEqual(sorted(rm_calls), sorted(
                            f"{new_project}_{v}" for v in
                            ("lf-v4-pg19", "lf-v4-redis", "lf-v4-clickhouse", "lf-v4-minio")))

    def test_runbook_rollback_project_name_command_generates_valid_name(self):
        """LF-N1: execute the manual's own NEW_PROJECT command and feed it to lf-restore.sh."""
        doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
        rollback = doc[doc.index("### 4.5 "):]
        match = re.search(
            r'^export NEW_PROJECT="\$\{PROJECT\}-rollback-\$\(date -u ([^)]+)\)"$',
            rollback,
            re.MULTILINE,
        )
        self.assertIsNotNone(match, "could not find the NEW_PROJECT command in section 4.5")
        command = match.group(0)
        self.assertEqual(match.group(1), "+%Y%m%d%H%M%S")
        self.assertNotIn("%Y%m%dT%H%M%SZ", command)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            result = subprocess.run(
                ["/bin/sh", "-c", f'PROJECT=sovereignai-opc; {command}; printf "%s" "$NEW_PROJECT"'],
                text=True, capture_output=True, check=True,
            )
            generated = result.stdout
            self.assertRegex(generated, r"^sovereignai-opc-rollback-[0-9]{14}$")
            self.assertRegex(generated, r"^[a-z0-9][a-z0-9_-]*$")
            old_env = tmp_path / "old.env"
            old_env.write_text("LF_DB=placeholder\n")
            restore_dir = tmp_path / "restore"
            env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"],
                       PROJECT="sovereignai-opc")
            result = subprocess.run(
                ["sh", str(ROOT / "llmops/langfuse/lf-restore.sh"),
                 generated, str(tmp_path / "missing-backup"), str(old_env), str(restore_dir)],
                env=env, text=True, capture_output=True,
            )
            # The generated project name must pass lf-restore.sh's validation and reach
            # the next check; a name with uppercase T/Z would fail with rc=2 here.
            self.assertNotIn("Invalid Compose project name", result.stderr)
            self.assertIn("Backup directory not found", result.stderr)
            self.assertFalse(restore_dir.exists())

    def test_advanced_up_refuses_old_volume_auto_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log = tmp_path / "docker.log"
            docker = tmp_path / "docker"
            docker.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
case "$1" in
  volume)
    case "$3" in
      guard_lf-v4-*) exit 0 ;;
      *) echo "Error response from daemon: get $3: no such volume" >&2; exit 1 ;;
    esac ;;
  compose) exit 1 ;;
  *) exit 0 ;;
esac
""")
            docker.chmod(0o700)
            stack = ROOT / "llmops/stack.sh"
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env",
                       LLMOPS_PROJECT_NAME="guard",
                       PATH=tmp + ":" + os.environ["PATH"])
            subprocess.check_call([stack, "init"], env=env, stdout=subprocess.DEVNULL)
            secrets = Path(env["LLMOPS_ENV_FILE"] + ".langfuse")
            legacy = "".join(
                f"LF_{name}={index:064x}\n"
                for index, name in enumerate(
                    "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
                )
            )
            secrets.write_text(legacy)
            secrets.chmod(0o600)
            result = subprocess.run([stack, "opc", "advanced", "up", "-d"], env=env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Refusing to upgrade existing Langfuse volumes", result.stderr)
            self.assertIn("LANGFUSE-HARDENING.md section 4.1", result.stderr)
            self.assertEqual(secrets.read_text(), legacy)
            calls = log.read_text().splitlines()
            self.assertTrue(any(call.startswith("volume inspect guard_lf-v4-") for call in calls))
            self.assertFalse(any("compose" in call for call in calls))
            log.write_text("")
            env["LLMOPS_PROJECT_NAME"] = "fresh"
            result = subprocess.run([stack, "opc", "advanced", "up", "-d"], env=env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            upgraded = secrets.read_text()
            self.assertTrue(upgraded.startswith(legacy))
            self.assertIn("LF_DB_APP=", upgraded)
            self.assertIn("LF_S3_APP=", upgraded)
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            self.assertIn("lf-backup.sh", doc)
            self.assertIn("不会再自动补键原地升级旧卷", doc)

    def test_docker_unavailable_and_old_volume_env_guards(self):
        """LF-N5: Docker outage never edits env files; old volumes never get auto-generated keys."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log = tmp_path / "docker.log"
            docker = tmp_path / "docker"
            docker.write_text(f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if args and args[0] == "info":
    sys.exit(int(os.environ.get("FAKE_INFO_RC", "0")))
if args and args[0] == "volume":
    names = set(filter(None, os.environ.get("FAKE_VOLUMES", "").split(",")))
    if len(args) >= 3 and args[1] == "inspect":
        if "FAKE_VOLUME_INSPECT_ERROR" in os.environ:
            sys.stderr.write(os.environ.get("FAKE_VOLUME_INSPECT_ERROR", "") + "\\n")
            sys.exit(1)
        if args[2] in names:
            sys.exit(0)
        sys.stderr.write("Error response from daemon: get " + args[2] + ": no such volume\\n")
        sys.exit(1)
    sys.exit(1)
if args and args[0] == "compose":
    sys.exit(int(os.environ.get("FAKE_COMPOSE_RC", "0")))
sys.exit(0)
""")
            docker.chmod(0o700)
            stack = ROOT / "llmops/stack.sh"
            project = "lf-guard-test"
            env_file = tmp_path / "test.env"
            secrets = tmp_path / "test.env.langfuse"
            env = dict(os.environ, LLMOPS_ENV_FILE=str(env_file),
                       LLMOPS_PROJECT_NAME=project,
                       PATH=tmp + ":" + os.environ["PATH"])
            subprocess.check_call([stack, "init"], env=env, stdout=subprocess.DEVNULL)
            base_before = env_file.read_bytes()
            legacy = "".join(
                f"LF_{name}={index:064x}\n"
                for index, name in enumerate(
                    "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET".split()
                )
            )
            full = legacy + "LF_DB_APP=" + "a" * 64 + "\nLF_S3_APP=" + "b" * 64 + "\n"

            def calls():
                if not log.exists():
                    return []
                return [json.loads(line) for line in log.read_text().splitlines() if line]

            def reset():
                log.write_text("")

            # 1) Docker unavailable: no file modifications, no volume/compose calls.
            secrets.write_text(legacy)
            secrets.chmod(0o600)
            before = secrets.read_bytes()
            reset()
            result = subprocess.run([stack, "opc", "advanced", "up", "-d"],
                                    env=dict(env, FAKE_INFO_RC="1", FAKE_VOLUMES=""),
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Docker engine is unavailable", result.stderr)
            self.assertIn("No files were changed", result.stderr)
            self.assertEqual(secrets.read_bytes(), before)
            self.assertEqual(env_file.read_bytes(), base_before)
            called = calls()
            self.assertEqual(called, [["info"]])
            # Explicit init-langfuse with a missing file must not create keys when Docker is down.
            secrets.unlink()
            reset()
            result = subprocess.run(
                [stack, "init-langfuse"],
                env=dict(env, FAKE_INFO_RC="1", FAKE_VOLUMES=f"{project}_lf-v4-pg19"),
                text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Docker engine is unavailable", result.stderr)
            self.assertFalse(secrets.exists())
            self.assertEqual(env_file.read_bytes(), base_before)
            self.assertEqual(calls(), [["info"]])

            # 2) Old volume exists and env file is missing: refuse without generating keys.
            old_volumes = f"{project}_lf-v4-pg19"
            for args in (["opc", "advanced", "up", "-d"], ["init-langfuse"]):
                with self.subTest(old_volume_missing_env=args):
                    if secrets.exists():
                        secrets.unlink()
                    reset()
                    result = subprocess.run(
                        [stack, *args],
                        env=dict(env, FAKE_INFO_RC="0", FAKE_VOLUMES=old_volumes),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Refusing", result.stderr)
                    self.assertIn("section 4.1", result.stderr)
                    self.assertFalse(secrets.exists())
                    self.assertEqual(env_file.read_bytes(), base_before)
                    called = calls()
                    self.assertEqual(called[0], ["info"])
                    self.assertTrue(any(call[:2] == ["volume", "inspect"] for call in called))
                    self.assertFalse(any(call[:1] == ["compose"] for call in called))

            # 3) Old volume exists and env file is missing keys (both app and required keys).
            for label, content in (
                ("legacy-10-keys", legacy),
                ("missing-required-key", "".join(
                    line for line in full.splitlines(keepends=True)
                    if not line.startswith("LF_ENCRYPTION="))),
            ):
                with self.subTest(old_volume_missing_key=label):
                    secrets.write_text(content)
                    secrets.chmod(0o600)
                    before = secrets.read_bytes()
                    reset()
                    result = subprocess.run(
                        [stack, "opc", "advanced", "up", "-d"],
                        env=dict(env, FAKE_INFO_RC="0", FAKE_VOLUMES=old_volumes),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Refusing to upgrade existing Langfuse volumes", result.stderr)
                    self.assertIn("section 4.1", result.stderr)
                    self.assertEqual(secrets.read_bytes(), before)
                    self.assertEqual(env_file.read_bytes(), base_before)
                    called = calls()
                    self.assertEqual(called[0], ["info"])
                    self.assertTrue(any(call[:2] == ["volume", "inspect"] for call in called))
                    self.assertFalse(any(call[:1] == ["compose"] for call in called))

            # 4) Fresh install: no old volume and no env file generates 12 random keys, 600.
            secrets.unlink(missing_ok=True)
            reset()
            result = subprocess.run(
                [stack, "init-langfuse"],
                env=dict(env, FAKE_INFO_RC="0", FAKE_VOLUMES=""),
                text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            generated = secrets.read_text()
            self.assertEqual(
                sorted(line.split("=", 1)[0] for line in generated.splitlines()),
                sorted("LF_" + name for name in
                       "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET DB_APP S3_APP".split()))
            for line in generated.splitlines():
                self.assertRegex(line, r"^LF_[A-Z0-9_]+=[a-f0-9]{64}$")
            self.assertEqual(secrets.stat().st_mode & 0o777, 0o600)
            self.assertEqual(env_file.read_bytes(), base_before)
            called = calls()
            self.assertEqual(called[0], ["info"])
            self.assertTrue(any(call[:2] == ["volume", "inspect"] for call in called))
            # Explicit init-langfuse on an old 10-key file still retires only the two app keys (F-4).
            secrets.write_text(legacy)
            secrets.chmod(0o600)
            reset()
            result = subprocess.run(
                [stack, "init-langfuse"],
                env=dict(env, FAKE_INFO_RC="0", FAKE_VOLUMES=old_volumes),
                text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            upgraded = secrets.read_text()
            self.assertTrue(upgraded.startswith(legacy))
            added = [line.split("=", 1)[0] for line in upgraded[len(legacy):].splitlines() if line]
            self.assertEqual(sorted(added), ["LF_DB_APP", "LF_S3_APP"])

            # 5) W-2: with no LLMOPS_PROJECT_NAME/PROJECT the default Compose
            # project name "sovereignai-opc" is checked. Existing default old
            # volumes must block generation/upgrade just like explicit names.
            default_env = dict(env)
            default_env.pop("LLMOPS_PROJECT_NAME", None)
            default_env.pop("PROJECT", None)
            default_volume = "sovereignai-opc_lf-v4-pg19"
            fresh_env_file = tmp_path / "default.env"
            default_env["LLMOPS_ENV_FILE"] = str(fresh_env_file)
            default_env.pop("LLMOPS_LANGFUSE", None)
            subprocess.check_call([stack, "init"], env=default_env,
                                  stdout=subprocess.DEVNULL)
            default_base = fresh_env_file.read_bytes()
            default_secrets = Path(str(fresh_env_file) + ".langfuse")
            default_secrets.unlink(missing_ok=True)
            reset()
            result = subprocess.run(
                [stack, "init-langfuse"],
                env=dict(default_env, FAKE_INFO_RC="0", FAKE_VOLUMES=default_volume),
                text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Existing Langfuse volume sovereignai-opc_lf-v4-pg19 found",
                          result.stderr)
            self.assertIn("Refusing to generate new Langfuse credentials", result.stderr)
            self.assertFalse(default_secrets.exists())
            self.assertEqual(fresh_env_file.read_bytes(), default_base)
            called = calls()
            self.assertTrue(any(call[:3] == ["volume", "inspect", default_volume]
                                for call in called))
            self.assertFalse(any(call[:1] == ["compose"] for call in called))
            # Empty or missing-key default env files never get replacement keys.
            for label, content in (
                ("empty", ""),
                ("missing-required-key", "".join(
                    line for line in legacy.splitlines(keepends=True)
                    if not line.startswith("LF_SALT="))),
            ):
                with self.subTest(default_project_env=label):
                    default_secrets.write_text(content)
                    default_secrets.chmod(0o600)
                    before = default_secrets.read_bytes()
                    reset()
                    result = subprocess.run(
                        [stack, "init-langfuse"],
                        env=dict(default_env, FAKE_INFO_RC="0", FAKE_VOLUMES=default_volume),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(default_secrets.read_bytes(), before)
                    self.assertFalse(any(line.startswith("LF_DB_APP=")
                                         for line in default_secrets.read_text().splitlines()))
            # advanced up also refuses a default-project old volume when the env
            # file is missing or incomplete.
            for label, content in (("missing", None), ("legacy-10-keys", legacy)):
                with self.subTest(default_project_up=label):
                    default_secrets.unlink(missing_ok=True)
                    if content is not None:
                        default_secrets.write_text(content)
                        default_secrets.chmod(0o600)
                    before = None if content is None else default_secrets.read_bytes()
                    reset()
                    result = subprocess.run(
                        [stack, "opc", "advanced", "up", "-d"],
                        env=dict(default_env, FAKE_INFO_RC="0", FAKE_VOLUMES=default_volume),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Refusing", result.stderr)
                    self.assertEqual(default_secrets.exists(), content is not None)
                    if content is not None:
                        self.assertEqual(default_secrets.read_bytes(), before)
                    called = calls()
                    self.assertTrue(any(call[:3] == ["volume", "inspect", default_volume]
                                        for call in called))
                    self.assertFalse(any(call[:1] == ["compose"] for call in called))
            # Fresh default project with no old volumes still generates 12 keys.
            default_secrets.unlink(missing_ok=True)
            reset()
            result = subprocess.run(
                [stack, "init-langfuse"],
                env=dict(default_env, FAKE_INFO_RC="0", FAKE_VOLUMES=""),
                text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            generated = default_secrets.read_text()
            self.assertEqual(
                sorted(line.split("=", 1)[0] for line in generated.splitlines()),
                sorted("LF_" + name for name in
                       "DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET DB_APP S3_APP".split()))
            self.assertEqual(default_secrets.stat().st_mode & 0o777, 0o600)
            self.assertEqual(fresh_env_file.read_bytes(), default_base)
            called = calls()
            self.assertTrue(any(call[:3] == ["volume", "inspect",
                                             "sovereignai-opc_lf-v4-pg19"]
                                for call in called))

            # 6) W-3: any volume inspect error other than an explicit
            # "no such volume"/"No such volume" stops non-zero and changes no
            # files (never treated as a fresh install).
            for label, error in (
                ("permission", "Error response from daemon: permission denied"),
                ("daemon", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"),
                ("context", "Error: context \"other\": context not found"),
                ("unknown", "some unexpected docker error"),
                ("empty", ""),
            ):
                with self.subTest(volume_inspect_error=label):
                    # init-langfuse with missing file must not generate keys.
                    secrets.unlink(missing_ok=True)
                    secrets.write_text(legacy)  # restore known state after test
                    secrets.unlink()
                    reset()
                    result = subprocess.run(
                        [stack, "init-langfuse"],
                        env=dict(env, FAKE_INFO_RC="0", FAKE_VOLUMES="",
                                 FAKE_VOLUME_INSPECT_ERROR=error),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Failed to inspect Docker volume", result.stderr)
                    self.assertIn("No files were changed", result.stderr)
                    self.assertNotIn("Docker engine is unavailable", result.stderr)
                    self.assertFalse(secrets.exists())
                    self.assertEqual(env_file.read_bytes(), base_before)
                    self.assertFalse(any(call[:1] == ["compose"] for call in calls()))
                    # advanced up with an old 10-key file must not add keys or
                    # start Compose when volume inspection fails.
                    secrets.write_text(legacy)
                    secrets.chmod(0o600)
                    before = secrets.read_bytes()
                    reset()
                    result = subprocess.run(
                        [stack, "opc", "advanced", "up", "-d"],
                        env=dict(env, FAKE_INFO_RC="0", FAKE_VOLUMES=old_volumes,
                                 FAKE_VOLUME_INSPECT_ERROR=error),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Failed to inspect Docker volume", result.stderr)
                    self.assertEqual(secrets.read_bytes(), before)
                    self.assertEqual(env_file.read_bytes(), base_before)
                    self.assertFalse(any(call[:1] == ["compose"] for call in calls()))
            doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
            self.assertIn("按默认 Compose 项目名 `sovereignai-opc` 检查旧卷", doc)
            self.assertIn("`no such volume`/`No such volume`", doc)
            self.assertIn("其他 inspect 错误一律非 0 停止且不修改任何文件", doc)

    def test_db_init_script_contract(self):
        script = ROOT / "llmops/langfuse/lf-db-init.sh"
        source = script.read_text()
        self.assertIn(r"\getenv app_pw LF_DB_APP_PASSWORD", source)
        self.assertIn(
            'export PGOPTIONS="-c role=none -c search_path=pg_catalog,pg_temp '
            '-c default_transaction_read_only=off -c log_min_error_statement=panic '
            '-c statement_timeout=0 -c lock_timeout=10000 '
            '-c idle_in_transaction_session_timeout=0 -c idle_session_timeout=0"',
            source,
        )
        self.assertEqual(source.count("pg_catalog.pg_advisory_lock(721148041)"), 2)
        self.assertIn("-d postgres", source)
        self.assertIn("ALTER DATABASE langfuse RESET ALL", source)
        self.assertIn("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC", source)
        self.assertIn("REVOKE CONNECT ON DATABASE template1 FROM PUBLIC", source)
        self.assertIn("ALTER ROLE langfuse_app RESET ALL", source)
        self.assertIn("ALTER ROLE langfuse_app IN DATABASE langfuse RESET ALL", source)
        self.assertIn("tuple concurrently updated", source)
        self.assertIn("pg_auth_members", source)
        self.assertIn("am.grantor::regrole", source)
        self.assertIn("REVOKE %I FROM langfuse_app GRANTED BY %I", source)
        self.assertIn("still has role memberships after cleanup", source)
        self.assertIn("d.deptype = 'e'", source)
        self.assertIn("CREATEROLE NOREPLICATION NOBYPASSRLS", source)
        self.assertIn("NOSUPERUSER", source)
        self.assertIn("-c lock_timeout=10000", source)
        self.assertIn("Timed out waiting for the PostgreSQL initialization lock", source)
        self.assertNotIn("-c lock_timeout=0", source)
        self.assertIn("ALTER DATABASE langfuse OWNER TO langfuse_app", source)
        self.assertIn("GRANT USAGE, CREATE ON SCHEMA public TO langfuse_app", source)
        self.assertNotIn("REASSIGN OWNED", source)
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "psql"
            capture = Path(tmp) / "capture"
            fake.write_text(f"""#!/bin/sh
printf '%s\\n' "$@" >> "{capture}.args"
printf '%s\\n' "---" >> "{capture}.args"
printf '%s' "$PGOPTIONS" > "{capture}.pgoptions"
cat >> "{capture}.sql"
if [ "${{FAKE_PG_LOCK_TIMEOUT:-0}}" = 1 ]; then
    echo 'ERROR:  canceling statement due to lock timeout' >&2
    exit 3
fi
""")
            fake.chmod(0o700)
            env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"],
                       PGHOST="lf-db", PGUSER="langfuse", PGPASSWORD="admin-test",
                       PGDATABASE="langfuse", LF_DB_APP_PASSWORD="app-test-secret")
            subprocess.check_call(["sh", str(script)], env=env)
            args = Path(str(capture) + ".args").read_text()
            sql = Path(str(capture) + ".sql").read_text()
            pgoptions = Path(str(capture) + ".pgoptions").read_text()
            self.assertNotIn("app-test-secret", args)
            self.assertIn("ON_ERROR_STOP=1", args)
            self.assertIn("-d\npostgres", args)
            self.assertIn("-d\nlangfuse", args)
            self.assertEqual(args.count("---"), 2)
            self.assertEqual(
                pgoptions,
                "-c role=none -c search_path=pg_catalog,pg_temp -c default_transaction_read_only=off "
                "-c log_min_error_statement=panic -c statement_timeout=0 -c lock_timeout=10000 "
                "-c idle_in_transaction_session_timeout=0 -c idle_session_timeout=0",
            )
            self.assertIn("ALTER DATABASE langfuse RESET ALL", sql)
            self.assertEqual(sql.count("pg_catalog.pg_advisory_lock(721148041)"), 2)
            self.assertIn("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC", sql)
            self.assertIn("REVOKE CONNECT ON DATABASE template1 FROM PUBLIC", sql)
            self.assertIn("ALTER ROLE langfuse_app RESET ALL", sql)
            self.assertIn("ALTER ROLE langfuse_app IN DATABASE langfuse RESET ALL", sql)
            self.assertIn("am.grantor::regrole", sql)
            self.assertIn("REVOKE %I FROM langfuse_app GRANTED BY %I", sql)
            self.assertIn("still has role memberships after cleanup", sql)
            self.assertIn("d.deptype = 'e'", sql)
            self.assertIn("CREATE ROLE langfuse_app LOGIN NOSUPERUSER", sql)
            self.assertIn("ALTER TABLE public.%I OWNER TO langfuse_app", sql)
            self.assertIn("ALTER FUNCTION public.%I(%s) OWNER TO langfuse_app", sql)
            # Lock timeout (e.g. langfuse_app pre-holding advisory lock
            # 721148041 in the langfuse database) fails clearly and non-zero
            # without retrying as a catalog race.
            timeout_env = dict(env, FAKE_PG_LOCK_TIMEOUT="1")
            result = subprocess.run(["sh", str(script)], env=timeout_env,
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Timed out waiting for the PostgreSQL initialization lock",
                          result.stderr)
            self.assertIn("lock timeout", result.stderr)
            self.assertIn("advisory lock 721148041", result.stderr)
            env.pop("LF_DB_APP_PASSWORD")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script)], env=env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_documentation_queries_pin_pgoptions(self):
        doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
        self.assertIn(
            '-e "PGOPTIONS=-c role=none -c search_path=pg_catalog,pg_temp '
            '-c default_transaction_read_only=off -c log_min_error_statement=panic '
            '-c statement_timeout=0 -c lock_timeout=10000 '
            '-c idle_in_transaction_session_timeout=0 -c idle_session_timeout=0" lf-db',
            doc,
        )
        self.assertIn("PGOPTIONS=-c role=none", doc)
        self.assertIn("advisory lock", doc)
        self.assertIn("lock_timeout=10000", doc)
        self.assertNotIn("lock_timeout=0", doc)
        self.assertIn("`lock timeout`", doc)
        # W-5: SECURITY DEFINER inventory must include built-in/system schemas.
        self.assertIn("WHERE p.prosecdef\nORDER BY 1;", doc)
        self.assertNotIn("oid >= 16384", doc)
        self.assertNotIn("oid>=16384", doc)
        self.assertIn("被改写为 SECURITY DEFINER 的内置函数", doc)
        self.assertIn("正常 Langfuse/PostgreSQL 19.0 库的内置函数也没有 SECURITY DEFINER", doc)

    def test_minio_init_script_and_policy_contract(self):
        policy = json.loads((ROOT / "llmops/langfuse/lf-minio-policy.json").read_text())
        self.assertEqual(policy["Version"], "2012-10-17")
        allow = [statement for statement in policy["Statement"] if statement["Effect"] == "Allow"]
        deny = [statement for statement in policy["Statement"] if statement["Effect"] == "Deny"]
        self.assertEqual([statement["Resource"] for statement in allow],
                         [["arn:aws:s3:::langfuse"], ["arn:aws:s3:::langfuse/*"]])
        actions = [action for statement in allow for action in statement["Action"]]
        self.assertTrue(actions)
        self.assertTrue(all(action.startswith("s3:") for action in actions))
        for forbidden in ("s3:CreateBucket", "s3:DeleteBucket", "s3:*", "*"):
            self.assertNotIn(forbidden, actions)
        expected = {"s3:GetBucketLocation", "s3:ListBucket", "s3:ListBucketMultipartUploads",
                    "s3:GetObject", "s3:PutObject", "s3:DeleteObject",
                    "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"}
        self.assertEqual(set(actions), expected)
        self.assertEqual(len(deny), 1)
        self.assertEqual(deny[0]["Action"], ["admin:CreateServiceAccount"])
        self.assertTrue(deny[0]["Resource"])
        self.assertTrue(all(resource.startswith("arn:aws:s3:::")
                            for resource in deny[0]["Resource"]))
        script = ROOT / "llmops/langfuse/lf-minio-init.sh"
        source = script.read_text()
        self.assertNotIn("set -x", source)
        self.assertIn("mc_local mb --ignore-existing local/langfuse", source)
        self.assertIn("mc_local admin policy create local langfuse-rw", source)
        self.assertIn("mc_local admin user add local", source)
        self.assertIn("mc_local admin policy attach local langfuse-rw --user", source)
        self.assertIn(
            'mc_local admin accesskey sts-revoke local "$LF_S3_APP_USER" --all',
            source,
        )
        self.assertIn('mc_local admin user info local "$LF_S3_APP_USER" --json', source)
        self.assertIn("mc_local admin group ls local --json", source)
        self.assertIn('mc_local admin group info local "$1" --json', source)
        self.assertIn('mc_local admin policy detach local "$_policy" --user "$LF_S3_APP_USER"', source)
        self.assertIn('mc_local admin group rm local "$_group" "$LF_S3_APP_USER"', source)
        self.assertIn("j_parse_root", source)
        self.assertIn("j_parse_memberof", source)
        # The old text scraping branch that missed a group literally named
        # "Members:" must be gone.
        self.assertNotIn("Members:", source)
        self.assertNotIn("tr -d '[:space:]'", source)
        self.assertIn("MC_HOST_local=", source)
        self.assertNotIn("mc alias set", source)

        def run_fake(tmp_path, state, extra_env=None):
            state_file = tmp_path / "state.json"
            state_file.write_text(json.dumps(state))
            log = tmp_path / "mc.log"
            env_log = tmp_path / "mc.env"
            stdin_log = tmp_path / "mc.stdin"
            fake = tmp_path / "mc"
            fake.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
with open({str(env_log)!r}, "a") as fh:
    fh.write(os.environ.get("MC_HOST_local", "") + "\\n")
state_file = Path({str(state_file)!r})
state = json.loads(state_file.read_text())
def save():
    state_file.write_text(json.dumps(state, ensure_ascii=False))
def out(obj):
    text = json.dumps(obj, ensure_ascii=False)
    # Mimic Go encoding/json HTML escaping so the parser must decode \\uXXXX.
    text = text.replace("&", "\\\\u0026").replace("<", "\\\\u003c").replace(">", "\\\\u003e")
    print(text)
if args[:1] == ["mb"]:
    sys.exit(0)
if args[:3] == ["admin", "policy", "create"]:
    sys.exit(int(state.get("fail_policy_create", 0)))
if args[:3] == ["admin", "user", "add"]:
    with open({str(stdin_log)!r}, "w") as fh:
        fh.write(sys.stdin.read())
    sys.exit(int(state.get("fail_user_add", 0)))
if args[:3] == ["admin", "policy", "attach"]:
    if state.get("fail_attach"):
        sys.exit(1)
    policy = args[4]
    policies = state.setdefault("policies", [])
    if policy not in policies:
        policies.append(policy)
    save()
    sys.exit(0)
if args[:3] == ["admin", "accesskey", "sts-revoke"]:
    sys.exit(int(state.get("fail_sts_revoke", 0)))
if args[:3] == ["admin", "user", "info"]:
    if state.get("fail_user_info_rc"):
        print('{{"status":"error","error":{{"message":"no such user"}}}}')
        sys.exit(1)
    if state.get("fail_user_info_status"):
        out({{"status": "error", "error": {{"message": "denied"}}}})
        sys.exit(0)
    policies = state.setdefault("policies", [])
    resp = {{"status": "success", "accessKey": args[4], "userStatus": "enabled"}}
    if policies:
        resp["policyName"] = ",".join(policies)
    member_of = [{{"name": g}}
                 for g, members in state.setdefault("groups", {{}}).items()
                 if args[4] in members]
    if state.get("stale_member_of"):
        member_of.append({{"name": state["stale_member_of"]}})
    if member_of:
        resp["memberOf"] = member_of
    out(resp)
    sys.exit(0)
if args[:3] == ["admin", "policy", "detach"]:
    if state.get("fail_detach"):
        sys.exit(1)
    policy = args[4]
    if state.get("noop_detach"):
        sys.exit(0)
    policies = state.setdefault("policies", [])
    if policy not in policies:
        sys.exit(1)
    policies.remove(policy)
    save()
    sys.exit(0)
if args[:3] == ["admin", "group", "ls"]:
    if state.get("fail_group_ls"):
        sys.exit(1)
    groups = sorted(state.setdefault("groups", {{}}).keys())
    resp = {{"status": "success"}}
    if groups or not state.get("omit_empty_groups"):
        resp["groups"] = groups
    out(resp)
    sys.exit(0)
if args[:3] == ["admin", "group", "info"]:
    group = args[4]
    if group in state.get("fail_group_info", []) or state.get("fail_all_group_info"):
        out({{"status": "error", "error": {{"message": "Unable to fetch group info"}}}})
        sys.exit(1)
    groups = state.setdefault("groups", {{}})
    if group not in groups:
        out({{"status": "error", "error": {{"message": "no such group"}}}})
        sys.exit(1)
    resp = {{"status": "success", "groupName": group, "groupStatus": "enabled"}}
    if groups[group]:
        resp["members"] = groups[group]
    out(resp)
    sys.exit(0)
if args[:3] == ["admin", "group", "rm"]:
    group = args[4]
    user = args[5]
    if group in state.get("fail_group_rm", []):
        sys.exit(1)
    groups = state.setdefault("groups", {{}})
    if group not in groups:
        sys.exit(1)
    if user in groups[group]:
        groups[group] = [m for m in groups[group] if m != user]
        save()
    sys.exit(0)
print(f"unexpected mc call: {{args}}", file=sys.stderr)
sys.exit(1)
""")
            fake.chmod(0o700)
            env = dict(os.environ, PATH=str(tmp_path) + ":" + os.environ["PATH"],
                       MINIO_ROOT_USER="root-test", MINIO_ROOT_PASSWORD="root-test-secret",
                       LF_S3_APP_USER="langfuse-app", LF_S3_APP_PASSWORD="app-test-secret",
                       MC_CONFIG_DIR=str(tmp_path / "mc-config"))
            if extra_env:
                env.update(extra_env)
            log.write_text("")
            env_log.write_text("")
            stdin_log.unlink(missing_ok=True)
            result = subprocess.run(["sh", str(script)], env=env, text=True,
                                    capture_output=True)
            calls = [json.loads(line) for line in log.read_text().splitlines() if line]
            envs = [line for line in env_log.read_text().splitlines() if line]
            stdin = stdin_log.read_text() if stdin_log.exists() else ""
            return result, calls, envs, stdin

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state = {
                "policies": ["consoleAdmin", "langfuse-rw"],
                "groups": {
                    "Members:": ["langfuse-app"],
                    "sp ace": ["langfuse-app"],
                    "star*": ["langfuse-app"],
                    "amp&x": ["langfuse-app"],
                    'quote"x': ["langfuse-app"],
                    "emptygroup": ["other-user"],
                },
            }
            result, calls, envs, stdin = run_fake(tmp_path, state)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("root-test-secret", result.stdout + result.stderr)
            self.assertNotIn("app-test-secret", result.stdout + result.stderr)
            flat = [" ".join(call) for call in calls]
            self.assertEqual(flat[0], "mb --ignore-existing local/langfuse")
            self.assertIn("admin policy create local langfuse-rw /etc/sovereignai/lf-minio-policy.json", flat)
            self.assertIn("admin user add local", flat)
            self.assertIn("admin policy attach local langfuse-rw --user langfuse-app", flat)
            self.assertIn("admin accesskey sts-revoke local langfuse-app --all", flat)
            self.assertIn("admin user info local langfuse-app --json", flat)
            self.assertIn("admin policy detach local consoleAdmin --user langfuse-app", flat)
            self.assertIn("admin group ls local --json", flat)
            for group in ("Members:", "sp ace", "star*", "amp&x", 'quote"x'):
                self.assertIn(["admin", "group", "info", "local", group, "--json"], calls)
                self.assertIn(["admin", "group", "rm", "local", group, "langfuse-app"], calls)
                self.assertIn(f"Removed langfuse-app from unexpected MinIO group: {group}",
                              result.stderr)
            self.assertIn(["admin", "group", "info", "local", "emptygroup", "--json"], calls)
            self.assertNotIn(["admin", "group", "rm", "local", "emptygroup", "langfuse-app"], calls)
            self.assertIn("Detached unexpected MinIO policy from langfuse-app: consoleAdmin",
                          result.stderr)
            self.assertGreater(flat.index("admin accesskey sts-revoke local langfuse-app --all"),
                               flat.index("admin user add local"))
            for call in calls:
                joined = " ".join(call)
                self.assertNotIn("root-test", joined)
                self.assertNotIn("app-test-secret", joined)
                self.assertNotIn("--requirepass", joined)
            self.assertEqual(stdin, "langfuse-app\napp-test-secret\n")
            self.assertEqual(set(envs), {"http://root-test:root-test-secret@lf-minio:9000"})
            final_state = json.loads((tmp_path / "state.json").read_text())
            self.assertEqual(final_state["policies"], ["langfuse-rw"])
            for group, members in final_state["groups"].items():
                self.assertNotIn("langfuse-app", members, group)

            # No groups and no extra policies (older/normal install): success with
            # no policy detach or group removal calls, even when empty arrays are omitted.
            result, calls, envs, _ = run_fake(tmp_path, {
                "policies": ["langfuse-rw"], "groups": {}, "omit_empty_groups": True,
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertIn(["admin", "group", "ls", "local", "--json"], calls)
            self.assertFalse(any(call[:3] == ["admin", "policy", "detach"] for call in calls))
            self.assertFalse(any(call[:3] == ["admin", "group", "rm"] for call in calls))

            # Attach is (re)done if the direct policy is missing or the detach
            # does not take effect; the loop is bounded and fails if it never
            # converges to exactly langfuse-rw.
            result, calls, _, _ = run_fake(tmp_path, {
                "policies": ["consoleAdmin", "langfuse-rw"], "groups": {},
                "noop_detach": True,
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Unable to reduce direct MinIO policies", result.stderr)
            self.assertEqual(
                sum(1 for call in calls if call[:3] == ["admin", "policy", "detach"]), 6)
            self.assertNotIn("Removed", result.stderr)

            # Failure to detach an unexpected policy is fatal and never reports success.
            result, calls, _, _ = run_fake(tmp_path, {
                "policies": ["consoleAdmin", "langfuse-rw"], "groups": {},
                "fail_detach": True,
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Failed to detach unexpected MinIO policy", result.stderr)
            self.assertEqual(json.loads((tmp_path / "state.json").read_text())["policies"],
                             ["consoleAdmin", "langfuse-rw"])

            # Unknown/special group whose info cannot be fetched (real MinIO
            # rejects a group name containing a newline): fail non-zero.
            result, calls, _, _ = run_fake(tmp_path, {
                "policies": ["langfuse-rw"],
                "groups": {"bad\ngroup": ["langfuse-app"]},
                "fail_group_info": ["bad\ngroup"],
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Failed to inspect MinIO group", result.stderr)
            self.assertFalse(any(call[:3] == ["admin", "group", "rm"] for call in calls))

            # Failure to remove the membership is fatal, as is a membership that
            # remains visible in the final user-info JSON.
            result, _, _, _ = run_fake(tmp_path, {
                "policies": ["langfuse-rw"],
                "groups": {"Members:": ["langfuse-app"]},
                "fail_group_rm": ["Members:"],
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Failed to remove langfuse-app from unexpected MinIO group",
                          result.stderr)
            result, _, _, _ = run_fake(tmp_path, {
                "policies": ["langfuse-rw"], "groups": {},
                "stale_member_of": "ghost-group",
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("still belongs to an unexpected MinIO group", result.stderr)

            # mc admin API errors, malformed JSON and missing credentials all fail
            # closed without reporting success.
            result, _, _, _ = run_fake(tmp_path, {
                "policies": ["langfuse-rw"], "groups": {}, "fail_user_info_status": True,
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("MinIO admin API reported failure", result.stderr)
            result, _, _, _ = run_fake(tmp_path, {
                "policies": ["langfuse-rw"], "groups": {}, "fail_group_ls": True,
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Failed to list MinIO groups", result.stderr)
            env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"],
                       MINIO_ROOT_USER="root-test", MINIO_ROOT_PASSWORD="root-test-secret",
                       LF_S3_APP_USER="langfuse-app", MC_CONFIG_DIR=tmp + "/mc-config")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", str(script)], env=env, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_resource_limits_match_documentation(self):
        doc = (ROOT / "deploy/compose/LANGFUSE-HARDENING.md").read_text()
        expected = {
            "langfuse": ("1g", "1", 256),
            "lf-worker": ("1g", "1", 256),
            "lf-db": ("512m", "1", 256),
            "lf-redis": ("256m", "1", 64),
            "lf-clickhouse": ("1g", "1", 1024),
            "lf-minio": ("512m", "1", 128),
            "lf-db-init": ("128m", "1", 64),
            "lf-minio-init": ("128m", "1", 64),
        }
        for name, (memory, cpus, pids) in expected.items():
            with self.subTest(service=name):
                rows = [line for line in doc.splitlines()
                        if line.startswith(f"| `{name}` |") and "no-new-privileges:true" in line]
                self.assertEqual(len(rows), 1)
                self.assertIn(f"`mem_limit: {memory}`", rows[0])
                self.assertIn(f"`cpus: {cpus}`", rows[0])
                self.assertIn(f"`pids_limit: {pids}`", rows[0])

    @unittest.skipUnless(shutil.which("docker"), "requires Docker Compose")
    def test_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env",
                       LLMOPS_PROJECT_NAME="test-compose")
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
                        users = {"langfuse": "65532:65532", "lf-worker": "65532:65532",
                                 "lf-db": "999:999", "lf-db-init": "999:999",
                                 "lf-redis": "999:999", "lf-clickhouse": "1001:1001",
                                 "lf-minio": "65532:65532", "lf-minio-init": "65532:65532"}
                        for name, user in users.items():
                            service = services[name]
                            self.assertEqual(service["user"], user)
                            self.assertEqual(service["cap_drop"], ["ALL"])
                            self.assertIn("no-new-privileges:true", service["security_opt"])
                            self.assertFalse(service.get("cap_add"))
                        limits = {
                            "langfuse": (1024 * 1024 * 1024, 1, 256),
                            "lf-worker": (1024 * 1024 * 1024, 1, 256),
                            "lf-db": (512 * 1024 * 1024, 1, 256),
                            "lf-db-init": (128 * 1024 * 1024, 1, 64),
                            "lf-redis": (256 * 1024 * 1024, 1, 64),
                            # ClickHouse 26.11 thread pools use ~190-235 pids idle
                            # and reach the old 256 limit within ~10 minutes of writes.
                            "lf-clickhouse": (1024 * 1024 * 1024, 1, 1024),
                            "lf-minio": (512 * 1024 * 1024, 1, 128),
                            "lf-minio-init": (128 * 1024 * 1024, 1, 64),
                        }
                        for name, (memory, cpus, pids) in limits.items():
                            service = services[name]
                            self.assertEqual(int(service["mem_limit"]), memory)
                            self.assertEqual(int(service["cpus"]), cpus)
                            self.assertEqual(service["pids_limit"], pids)
                        secrets_map = dict(
                            line.split("=", 1)
                            for line in secrets.read_text().splitlines()
                            if line and not line.startswith("#")
                        )
                        redis = services["lf-redis"]
                        self.assertEqual(redis["command"],
                                         ["redis-server", "/etc/sovereignai/redis.conf"])
                        self.assertNotIn(secrets_map["LF_REDIS"], " ".join(redis["command"]))
                        self.assertNotIn("--requirepass", " ".join(redis["command"]))
                        self.assertEqual(redis["configs"][0]["source"], "lf-redis-conf")
                        self.assertEqual(redis["configs"][0]["target"], "/etc/sovereignai/redis.conf")
                        self.assertIn(f'requirepass "{secrets_map["LF_REDIS"]}"',
                                      config["configs"]["lf-redis-conf"]["content"])
                        clickhouse = services["lf-clickhouse"]
                        self.assertEqual(clickhouse["entrypoint"],
                                         ["/bin/bash", "/etc/sovereignai/lf-clickhouse-entrypoint.sh"])
                        self.assertNotIn("CLICKHOUSE_SKIP_USER_SETUP", clickhouse["environment"])
                        self.assertNotIn("CLICKHOUSE_ALWAYS_RUN_INITDB_SCRIPTS", clickhouse["environment"])
                        self.assertEqual(clickhouse["environment"]["LF_CLICKHOUSE_APP_USER"], "langfuse_app")
                        self.assertEqual(clickhouse["environment"]["LF_CLICKHOUSE_APP_PASSWORD"],
                                         secrets_map["LF_CLICKHOUSE"])
                        self.assertNotIn("CLICKHOUSE_PASSWORD", clickhouse["environment"])
                        self.assertNotIn("LF_CLICKHOUSE_ADMIN_PASSWORD", clickhouse["environment"])
                        self.assertEqual(clickhouse["configs"][0]["source"], "lf-clickhouse-users")
                        self.assertEqual(clickhouse["configs"][0]["target"],
                                         "/etc/clickhouse-server/users.d/zz-langfuse.xml")
                        targets = {volume["target"] for volume in clickhouse["volumes"]}
                        self.assertTrue({
                            "/docker-entrypoint-initdb.d/lf-clickhouse-init.sh",
                            "/etc/sovereignai/lf-clickhouse-entrypoint.sh",
                            "/etc/sovereignai/lf-clickhouse-healthcheck.sh",
                        }.issubset(targets), targets)
                        self.assertEqual(clickhouse["healthcheck"]["test"],
                                         ["CMD", "/bin/sh", "/etc/sovereignai/lf-clickhouse-healthcheck.sh"])
                        users_conf = config["configs"]["lf-clickhouse-users"]["content"]
                        self.assertIn("<ip>127.0.0.1</ip>", users_conf)
                        self.assertIn("<ip>::1</ip>", users_conf)
                        self.assertIn('<default remove="remove">', users_conf)
                        self.assertIn("<langfuse_admin>", users_conf)
                        self.assertIn('<password from_env="LF_CLICKHOUSE_ADMIN_PASSWORD"/>',
                                      users_conf)
                        self.assertIn("<access_management>1</access_management>", users_conf)
                        self.assertNotIn(secrets_map["LF_CLICKHOUSE"], users_conf)
                        for name in ("langfuse", "lf-worker"):
                            app = services[name]
                            environment = app["environment"]
                            database_url = environment["DATABASE_URL"]
                            self.assertTrue(database_url.startswith("postgresql://langfuse_app:"))
                            self.assertIn(secrets_map["LF_DB_APP"] + "@lf-db", database_url)
                            self.assertNotIn(secrets_map["LF_DB"], database_url)
                            self.assertEqual(
                                environment["LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"], "langfuse-app")
                            self.assertEqual(
                                environment["LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"],
                                secrets_map["LF_S3_APP"])
                            self.assertEqual(environment["CLICKHOUSE_USER"], "langfuse_app")
                            self.assertEqual(environment["CLICKHOUSE_PASSWORD"],
                                             secrets_map["LF_CLICKHOUSE"])
                            rendered_env = " ".join(str(value) for value in environment.values())
                            self.assertNotIn(secrets_map["LF_DB"], rendered_env)
                            self.assertNotIn(secrets_map["LF_S3"], rendered_env)
                            self.assertEqual(
                                app["depends_on"]["lf-db-init"]["condition"],
                                "service_completed_successfully")
                            self.assertEqual(
                                app["depends_on"]["lf-minio-init"]["condition"],
                                "service_completed_successfully")
                        db_init = services["lf-db-init"]
                        self.assertEqual(db_init["restart"], "no")
                        self.assertEqual(db_init["environment"]["PGUSER"], "langfuse")
                        self.assertEqual(db_init["environment"]["PGPASSWORD"], secrets_map["LF_DB"])
                        self.assertEqual(db_init["environment"]["LF_DB_APP_PASSWORD"],
                                         secrets_map["LF_DB_APP"])
                        self.assertTrue(any(
                            volume["target"] == "/etc/sovereignai/lf-db-init.sh"
                            for volume in db_init["volumes"]))
                        minio = services["lf-minio"]
                        self.assertEqual(minio["environment"]["MINIO_ROOT_USER"], "langfuse-admin")
                        self.assertEqual(minio["environment"]["MINIO_ROOT_PASSWORD"],
                                         secrets_map["LF_S3"])
                        minio_init = services["lf-minio-init"]
                        self.assertEqual(minio_init["restart"], "no")
                        self.assertEqual(minio_init["environment"]["LF_S3_APP_USER"], "langfuse-app")
                        self.assertEqual(minio_init["environment"]["LF_S3_APP_PASSWORD"],
                                         secrets_map["LF_S3_APP"])
                        self.assertEqual(minio_init["environment"]["MINIO_ROOT_PASSWORD"],
                                         secrets_map["LF_S3"])
                        self.assertTrue(minio_init.get("read_only"))
                        targets = {volume["target"] for volume in minio_init["volumes"]}
                        self.assertEqual(targets, {"/etc/sovereignai/lf-minio-init.sh",
                                                   "/etc/sovereignai/lf-minio-policy.json"})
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
