"""Image selection, switching and runtime-contract tests."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import unittest

from l3_entry import fake_l3_entry
from llmops.scripts import images

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "llmops/stack.sh"
LOCK = ROOT / "deploy/compose/images.lock.env"


def lock_values():
    return dict(
        line.split("=", 1)
        for line in LOCK.read_text().splitlines()
        if line and not line.startswith("#")
    )


class ImageResolutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.env_file = self.temp / ".env"

    def test_missing_env_file_defaults_to_official_images(self):
        result = images.resolve(self.env_file, {})
        self.assertEqual(result["mode"], "official")
        self.assertFalse(result["legacy"])
        self.assertEqual(result["warnings"], [])
        lock = lock_values()
        self.assertEqual(result["env"]["LITELLM_IMAGE"], lock["OFFICIAL_LITELLM_IMAGE"])
        self.assertEqual(result["env"]["LITELLM_PYTHON"], "/app/.venv/bin/python")
        self.assertEqual(result["env"]["VLLM_CACHE_DIR"], "/home/vllm/.cache")

    def test_dhi_environment_variable_selects_dhi_images_and_paths(self):
        result = images.resolve(self.env_file, {"SOVEREIGNAI_IMAGES": "dhi"})
        self.assertEqual(result["mode"], "dhi")
        self.assertEqual(result["env"]["LITELLM_IMAGE"], lock_values()["DHI_LITELLM_IMAGE"])
        self.assertEqual(result["env"]["LITELLM_PYTHON"], "/opt/litellm/bin/python")
        self.assertEqual(result["env"]["VLLM_CACHE_DIR"], "/home/nonroot/.cache")

    def test_rollback_can_pin_the_previous_dhi_gateway_image(self):
        self.env_file.write_text("LITELLM_MASTER_KEY=sk-test\n")
        lock = lock_values()
        old = "dhi.io/litellm:1.110.0-debian13@sha256:" + "8" * 64
        result = images.resolve(self.env_file, {"LITELLM_IMAGE": old})
        self.assertEqual(result["env"]["LITELLM_IMAGE"], old)
        self.assertTrue(any("LITELLM_IMAGE override in use" in w for w in result["warnings"]))
        for value in ("", "dhi.io/litellm:1.110.0-debian13", "docker.io/litellm/litellm:v1@sha256:" + "8" * 64,
                      old + "; id", lock["DHI_LITELLM_IMAGE"]):
            with self.subTest(value=value):
                result = images.resolve(self.env_file, {"LITELLM_IMAGE": value})
                self.assertEqual(result["env"]["LITELLM_IMAGE"], lock["DHI_LITELLM_IMAGE"])
        # The login-free default never takes a gateway image from the shell.
        result = images.resolve(self.env_file, {"LITELLM_IMAGE": old, "SOVEREIGNAI_IMAGES": "official"})
        self.assertEqual(result["env"]["LITELLM_IMAGE"], lock["OFFICIAL_LITELLM_IMAGE"])

    def test_recorded_mode_is_used_without_override(self):
        self.env_file.write_text("SOVEREIGNAI_IMAGES=dhi\n")
        result = images.resolve(self.env_file, {})
        self.assertEqual(result["mode"], "dhi")
        self.assertFalse(result["legacy"])
        self.assertEqual(result["warnings"], [])
        self.env_file.write_text("SOVEREIGNAI_IMAGES=official\n")
        result = images.resolve(self.env_file, {})
        self.assertEqual(result["mode"], "official")

    def test_legacy_env_file_keeps_dhi_and_explains_how_to_switch(self):
        self.env_file.write_text("LITELLM_MASTER_KEY=sk-test\n")
        result = images.resolve(self.env_file, {})
        self.assertEqual(result["mode"], "dhi")
        self.assertTrue(result["legacy"])
        message = "\n".join(result["warnings"])
        self.assertIn("continuing with DHI", message)
        self.assertIn("SOVEREIGNAI_IMAGES=official", message)
        self.assertIn("SOVEREIGNAI_IMAGES=dhi", message)
        self.assertIn("IMAGES.md", message)

    def test_explicit_override_warns_about_volume_compatibility(self):
        self.env_file.write_text("SOVEREIGNAI_IMAGES=official\n")
        result = images.resolve(self.env_file, {"SOVEREIGNAI_IMAGES": "dhi"})
        self.assertEqual(result["mode"], "dhi")
        self.assertIn("overrides the value recorded", "\n".join(result["warnings"]))

    def test_invalid_modes_are_rejected(self):
        with self.assertRaises(images.ImageConfigError):
            images.resolve(self.env_file, {"SOVEREIGNAI_IMAGES": "latest"})
        self.env_file.write_text("SOVEREIGNAI_IMAGES=mirror\n")
        with self.assertRaises(images.ImageConfigError):
            images.resolve(self.env_file, {})

    def test_resolved_environment_matches_lock_file(self):
        lock = lock_values()
        for mode, prefix in (("official", "OFFICIAL_"), ("dhi", "DHI_")):
            result = images.resolve_images(mode, images.load_lock(LOCK))
            for key in images.IMAGE_KEYS:
                self.assertEqual(result[key], lock[prefix + key])
            self.assertEqual(result["POSTGRES_IMAGE"], lock["POSTGRES_IMAGE"])
            self.assertEqual(result["MINIO_IMAGE"], lock["MINIO_IMAGE"])
            self.assertNotEqual(result["VLLM_USER"], "0:0")
            self.assertNotEqual(result["REDIS_USER"], "0:0")
            self.assertNotEqual(result["CLICKHOUSE_USER"], "0:0")


class StackImageSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.env_file = self.temp / ".env"
        self.env = dict(os.environ)
        self.env.pop("SOVEREIGNAI_IMAGES", None)
        self.env["LLMOPS_ENV_FILE"] = str(self.env_file)
        self.env["LLMOPS_ONLINE"] = "0"
        # init-langfuse refuses to run when the default project already has volumes.
        self.env["LLMOPS_PROJECT_NAME"] = "sai-test-" + secrets.token_hex(4)

    def run_stack(self, *args, env=None, check=True, timeout=60):
        return subprocess.run(
            ["sh", str(STACK), *args],
            env=env or self.env,
            cwd=self.temp,
            text=True,
            capture_output=True,
            check=check,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )

    def fake_docker(self, body):
        path = self.temp / "docker"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)
        return str(self.temp) + os.pathsep + self.env["PATH"]

    def test_init_records_selected_mode(self):
        self.run_stack("init")
        self.assertIn("SOVEREIGNAI_IMAGES=official", self.env_file.read_text())
        self.env_file.unlink()
        dhi_env = dict(self.env, SOVEREIGNAI_IMAGES="dhi")
        self.run_stack("init", env=dhi_env)
        self.assertIn("SOVEREIGNAI_IMAGES=dhi", self.env_file.read_text())

    def test_langfuse_listens_for_its_health_check_but_stays_on_host_loopback(self):
        self.run_stack("init-langfuse")
        for mode in ("official", "dhi"):
            with self.subTest(mode=mode):
                env = dict(self.env, SOVEREIGNAI_IMAGES=mode, LF_PORT="3456")
                result = self.run_stack("opc", "advanced", "config", "--format", "json", env=env)
                services = json.loads(result.stdout)["services"]
                langfuse = services["langfuse"]
                self.assertEqual(langfuse["environment"]["HOSTNAME"], "0.0.0.0")
                self.assertIn("http://127.0.0.1:3000/", langfuse["healthcheck"]["test"][-1])
                self.assertNotIn("network_mode", langfuse)
                self.assertEqual(
                    [(p.get("host_ip"), p["published"], p["target"]) for p in langfuse["ports"]],
                    [("127.0.0.1", "3456", 3000)])
                self.assertEqual({name for name in services if name.startswith("lf-")
                                  and services[name].get("ports")}, set())

    def test_all_profiles_render_selected_images_and_paths(self):
        self.run_stack("init-langfuse")
        lock = lock_values()
        for mode, prefix, python, vllm_python, vllm_cache, redis_user in (
            ("official", "OFFICIAL_", "/app/.venv/bin/python", "/usr/bin/python3",
             "/home/vllm/.cache", "999:999"),
            ("dhi", "DHI_", "/opt/litellm/bin/python", "/opt/venv/bin/python",
             "/home/nonroot/.cache", "65532:65532"),
        ):
            env = dict(self.env)
            env.pop("SOVEREIGNAI_IMAGES", None)
            if mode == "dhi":
                env["SOVEREIGNAI_IMAGES"] = "dhi"
            for args in (("opc", "minimal"), ("opc", "standard"), ("opc", "advanced"),
                         ("enterprise",)):
                with self.subTest(mode=mode, args=args):
                    result = self.run_stack(*args, "config", "--format", "json", env=env)
                    services = json.loads(result.stdout)["services"]
                    self.assertEqual(services["litellm"]["image"], lock[prefix + "LITELLM_IMAGE"])
                    self.assertEqual(services["inference"]["image"],
                                     lock[prefix + ("VLLM_IMAGE" if args[0] == "enterprise" else "OLLAMA_IMAGE")])
                    self.assertEqual(services["redis"]["image"], lock[prefix + "REDIS_IMAGE"])
                    self.assertEqual(services["postgres"]["image"], lock["POSTGRES_IMAGE"])
                    self.assertEqual(services["litellm"]["healthcheck"]["test"][1], python)
                    self.assertEqual(services["litellm-migrate"]["entrypoint"],
                                     ["/app/.venv/bin/litellm" if mode == "official" else "/usr/bin/litellm"])
                    self.assertEqual(services["redis"]["user"], redis_user)
                    if args[0] == "enterprise":
                        self.assertEqual(services["inference"]["healthcheck"]["test"][1], vllm_python)
                        self.assertEqual(services["inference"]["volumes"][0]["target"], vllm_cache)
                    if args == ("opc", "advanced"):
                        self.assertEqual(services["langfuse"]["image"], lock[prefix + "LANGFUSE_IMAGE"])
                        self.assertEqual(services["lf-worker"]["image"],
                                         lock[prefix + "LANGFUSE_WORKER_IMAGE"])
                        self.assertEqual(services["lf-clickhouse"]["image"],
                                         lock[prefix + "CLICKHOUSE_IMAGE"])
                        self.assertEqual(services["lf-clickhouse"]["user"], "1001:1001")
                    hardened = {"litellm", "litellm-migrate", "inference", "redis",
                                "postgres", "postgres-init"}
                    if args[0] == "enterprise":
                        hardened.update({"inference-reasoning", "inference-embedding",
                                         "inference-reranking"})
                    tools = ({"mcp-agent", "clock", "weather"}
                             if args[0] == "opc" and args[1] != "minimal" else set())
                    for name in hardened:
                        service = services[name]
                        self.assertTrue(service.get("user") not in (None, "0:0", "0"), name)
                        self.assertEqual(service["cap_drop"], ["ALL"], name)
                        self.assertEqual(service["security_opt"], ["no-new-privileges:true"], name)
                    for name in tools:
                        service = services[name]
                        self.assertEqual(service["user"], "65532:65532", name)
                        self.assertTrue(service["read_only"], name)
                        self.assertIn("/tmp", service["tmpfs"], name)
                        self.assertEqual(service["cap_drop"], ["ALL"], name)
                        self.assertEqual(service["security_opt"], ["no-new-privileges:true"], name)

    def test_legacy_env_file_continues_with_dhi_and_explains_switch(self):
        self.run_stack("init")
        lines = self.env_file.read_text().splitlines(keepends=True)
        self.env_file.write_text("".join(line for line in lines
                                         if not line.startswith("SOVEREIGNAI_IMAGES=")))
        result = self.run_stack("opc", "minimal", "config", "--format", "json")
        self.assertIn("SOVEREIGNAI_IMAGES=official", result.stderr)
        self.assertIn("continuing with DHI", result.stderr)
        services = json.loads(result.stdout)["services"]
        self.assertTrue(services["litellm"]["image"].startswith("dhi.io/"))
        self.assertTrue(services["inference"]["image"].startswith("dhi.io/"))
        init_db = self.run_stack("init-db")
        self.assertIn("continuing with DHI", init_db.stderr)
        self.assertNotIn("SOVEREIGNAI_IMAGES=", self.env_file.read_text())
        explicit = self.run_stack("opc", "minimal", "config", "--format", "json",
                                  env=dict(self.env, SOVEREIGNAI_IMAGES="official"))
        self.assertIn("switches this installation away", explicit.stderr)
        self.assertTrue(json.loads(explicit.stdout)["services"]["litellm"]["image"].startswith("docker.io/"))

    def test_default_startup_prints_one_line_dhi_recommendation(self):
        self.run_stack("init")
        fake = self.fake_docker("""
case "$1" in
  volume) exit 0 ;;
  run) echo '{}' ;;
  compose)
    case "$*" in
      *"config --format json"*)
        echo '{"volumes":{"ollama-models":{"name":"models"},"ollama-home":{"name":"test_ollama-home"}},"services":{"litellm":{"image":"img","environment":{"MODEL_NAME":"chat"}}}}' ;;
      *) exit 0 ;;
    esac ;;
  *) exit 0 ;;
esac
""")
        env = dict(self.env, PATH=fake)
        result = self.run_stack("opc", "minimal", "up", env=env)
        lines = [line for line in result.stderr.splitlines() if "SOVEREIGNAI_IMAGES" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("Official public images are in use", lines[0])
        self.assertIn("strongly recommended", lines[0])
        self.assertIn("强烈建议", lines[0])
        self.assertLess(lines[0].index("strongly recommended"), lines[0].index("强烈建议"))
        self.assertIn("docker login dhi.io", lines[0])
        self.assertIn("SOVEREIGNAI_IMAGES=dhi", lines[0])

    def test_dhi_without_login_prints_login_hint_for_all_checks(self):
        log = self.temp / "docker.log"
        fake = self.fake_docker("""
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case "$1" in
  image|manifest) exit 1 ;;
  *) exit 0 ;;
esac
""")
        for command in ("guardrails-check", "l3-check", "kya-check"):
            with self.subTest(command=command):
                log.write_text("")
                env = dict(self.env, PATH=fake, SOVEREIGNAI_IMAGES="dhi", DOCKER_LOG=str(log))
                result = self.run_stack(command, env=env, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("docker login dhi.io", result.stderr)
                self.assertNotIn("run", log.read_text())

    def test_dhi_without_login_prints_hint_for_opc_and_enterprise_startup(self):
        self.run_stack("init")
        fake = self.fake_docker("""
case "$1" in
  compose)
    case "$*" in
      *"config --format json"*)
        echo '{"services":{"litellm":{"image":"dhi.io/litellm:1.115.1-debian13"},"inference":{"image":"dhi.io/vllm-openai:0.33.0-debian13"},"redis":{"image":"dhi.io/redis:8.10.5-debian13"},"postgres":{"image":"docker.io/library/postgres:19.0-trixie"}}}' ;;
      *) exit 0 ;;
    esac ;;
  image|manifest) exit 1 ;;
  *) exit 0 ;;
esac
""")
        for args in (("opc", "minimal", "up"), ("enterprise", "up")):
            with self.subTest(args=args):
                env = dict(self.env, PATH=fake, SOVEREIGNAI_IMAGES="dhi")
                result = self.run_stack(*args, env=env, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("docker login dhi.io", result.stderr)

    def test_entry_scripts_use_the_selected_python_path(self):
        log = self.temp / "docker.log"
        fake = self.fake_docker("""
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case "$1" in
  run)
    case " $* " in *" -d "*) echo fake-db-container ;; esac
    exit 0 ;;
  ps)
    case "$*" in *service=edge*) echo edge-id ;; esac
    exit 0 ;;
  compose)
    case "$*" in *" up "*) printf 'UP image=%s python=%s user=%s haproxy=%s\\n' \\
      "$LITELLM_IMAGE" "$LITELLM_PYTHON" "$LITELLM_USER" "$HAPROXY_IMAGE" >> "$DOCKER_LOG" ;; esac
    exit 0 ;;
  inspect)
    case "$*" in *HostPort*) echo "$L3_PORT $L3_CONTROL_PORT" ;; esac
    exit 0 ;;
  exec)
    case "$*" in *pg_isready*) exit 0 ;; *psql*) printf '7\\n' ;; esac
    exit 0 ;;
  *) exit 0 ;;
esac
""")
        for mode, python, image in (
            ("official", "/app/.venv/bin/python", "docker.io/litellm/litellm:v1.115.1"),
            ("dhi", "/opt/litellm/bin/python", "dhi.io/litellm:1.115.1-debian13"),
        ):
            for command in ("guardrails-check", "l3-check", "kya-check"):
                with self.subTest(mode=mode, command=command):
                    log.write_text("")
                    env = dict(self.env, PATH=fake, DOCKER_LOG=str(log))
                    if mode == "dhi":
                        env["SOVEREIGNAI_IMAGES"] = "dhi"
                    result = self.run_stack(command, env=env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    calls = log.read_text()
                    self.assertIn("--entrypoint " + python, calls)
                    self.assertIn(image, calls)
            with self.subTest(mode=mode, command="l3-serve"):
                log.write_text("")
                ports = [str(fake_l3_entry(self)) for _ in range(2)]
                env = dict(self.env, PATH=fake, DOCKER_LOG=str(log),
                           L3_ADMIN="x" * 32, L3_VOLUME="sai-test-l3",
                           L3_PORT=ports[0], L3_CONTROL_PORT=ports[1])
                if mode == "dhi":
                    env["SOVEREIGNAI_IMAGES"] = "dhi"
                result = self.run_stack("l3-serve", env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                up = [line for line in log.read_text().splitlines() if line.startswith("UP ")]
                self.assertEqual(len(up), 1)
                self.assertRegex(
                    up[0], f"^UP image={re.escape(image)}@sha256:[0-9a-f]{{64}} python={python} "
                    "user=65532:65532 haproxy=docker.io/library/haproxy:[^ ]+@sha256:[0-9a-f]{64}$")

    def test_l3_compose_uses_the_selected_images_and_runtime(self):
        tasks = ROOT / "control-plane/tasks"
        for mode in ("official", "dhi"):
            with self.subTest(mode=mode):
                selected = images.resolve(self.temp / "none", {"SOVEREIGNAI_IMAGES": mode})["env"]
                env = dict(self.env, **selected, L3_VOLUME="v", L3_PORT="1", L3_CONTROL_PORT="2",
                           L3_CONSOLE_DIR=str(tasks), L3_SOURCE="s", L3_REGISTRY_PROJECT="p")
                result = subprocess.run(
                    ["docker", "compose", "--env-file", "/dev/null", "-p", "p", "-f", str(tasks / "compose.yaml"),
                     "-f", str(tasks / "compose.langfuse.yaml"), "config", "--format", "json"],
                    env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                services = json.loads(result.stdout)["services"]
                self.assertEqual(services["l3"]["image"], selected["LITELLM_IMAGE"])
                self.assertEqual(services["l3"]["user"], selected["LITELLM_USER"])
                self.assertEqual(services["l3"]["entrypoint"][0], selected["LITELLM_PYTHON"])
                self.assertEqual(services["l3"]["healthcheck"]["test"][1], selected["LITELLM_PYTHON"])
                self.assertNotIn("ports", services["l3"])
                self.assertEqual({port["host_ip"] for port in services["edge"]["ports"]}, {"127.0.0.1"})
                for service in services.values():
                    self.assertRegex(service["image"], "@sha256:[0-9a-f]{64}$")
                    self.assertTrue(service["read_only"])
                    self.assertEqual(service["cap_drop"], ["ALL"])
                    self.assertEqual(service["security_opt"], ["no-new-privileges"])
                    self.assertNotIn("docker.sock", json.dumps(service["volumes"]))

    def test_moonshot_build_args_follow_image_mode(self):
        self.run_stack("init")
        lock = lock_values()
        for mode, prefix in (("official", "OFFICIAL_"), ("dhi", "DHI_")):
            env = dict(self.env)
            if mode == "dhi":
                env["SOVEREIGNAI_IMAGES"] = "dhi"
            result = self.run_stack("opc", "--profile", "eval", "config", "--format", "json",
                                    env=env)
            worker = json.loads(result.stdout)["services"]["moonshot"]
            self.assertEqual(worker["build"]["args"]["MOONSHOT_BUILD_IMAGE"],
                             lock[prefix + "MOONSHOT_BUILD_IMAGE"])
            self.assertEqual(worker["build"]["args"]["MOONSHOT_RUNTIME_IMAGE"],
                             lock[prefix + "MOONSHOT_RUNTIME_IMAGE"])
            self.assertTrue(worker["read_only"])
            self.assertEqual(worker["user"], "65532:65532")
            self.assertEqual(worker["cap_drop"], ["ALL"])


if __name__ == "__main__":
    unittest.main()
