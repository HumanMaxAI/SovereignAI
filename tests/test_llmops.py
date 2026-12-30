"""Deployment contract checks; requires the Docker Compose CLI, not its daemon."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "llmops/stack.sh"


class ComposeContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env_file = Path(self.temp.name) / ".env"
        self.env = dict(os.environ, LLMOPS_ENV_FILE=str(self.env_file), LLMOPS_ONLINE="0")
        self.run_stack("init")

    def run_stack(self, *args, online=False, check=True, mode=None):
        env = dict(self.env, LLMOPS_ONLINE="1" if online else "0")
        if mode is not None:
            env["SOVEREIGNAI_IMAGES"] = mode
        return subprocess.run(["sh", str(STACK), *args], env=env, cwd=self.temp.name,
                              text=True, capture_output=True, check=check)

    def render(self, profile, online=False, mode=None):
        return json.loads(self.run_stack(profile, "config", "--format", "json", online=online,
                                        mode=mode).stdout)

    def test_reference_models_match_with_and_without_example_settings(self):
        self.env.pop("OLLAMA_MODEL", None)
        self.env.pop("VLLM_MODEL", None)
        for defaults in ("example", "compose"):
            with self.subTest(defaults=defaults):
                opc = self.render("opc")["services"]
                self.assertEqual(opc["inference"]["environment"]["OLLAMA_MODEL"], "qwen3.5:2b")
                self.assertEqual(opc["litellm"]["environment"]["INFERENCE_MODEL"], "ollama_chat/qwen3.5:2b")
                enterprise = self.render("enterprise")["services"]
                self.assertEqual(enterprise["inference"]["command"][0], "Qwen/Qwen3.5-9B")
            lines = self.env_file.read_text().splitlines(keepends=True)
            self.env_file.write_text("".join(line for line in lines if not line.startswith(("OLLAMA_MODEL=", "VLLM_MODEL="))))

    def test_custom_model_ids_are_public_and_route_to_the_same_backend_model(self):
        self.env.update(OLLAMA_MODEL="qwen3.6:27b", VLLM_MODEL="Qwen/Qwen3.6-27B")
        for profile, provider in (("opc", "ollama_chat"), ("enterprise", "openai")):
            services = self.render(profile)["services"]
            backend = services["inference"]
            model = backend["environment"]["OLLAMA_MODEL"] if profile == "opc" else backend["command"][0]
            gateway = services["litellm"]["environment"]
            self.assertEqual(gateway["MODEL_NAME"], model)
            self.assertEqual(gateway["INFERENCE_MODEL"], f"{provider}/{model}")

    def test_init_is_private_and_does_not_replace_credentials(self):
        original = self.env_file.read_bytes()
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(self.run_stack("init", check=False).returncode, 0)
        self.assertEqual(original, self.env_file.read_bytes())

    def test_existing_environment_can_add_database_secrets_without_rotating_keys(self):
        original = "LITELLM_MASTER_KEY=sk-preserved\nVLLM_API_KEY=sk-also-preserved\n"
        self.env_file.write_text(original)
        self.run_stack("init-db")
        upgraded = self.env_file.read_text()
        self.assertTrue(upgraded.startswith(original))
        for name in ("POSTGRES_PASSWORD", "LITELLM_DB_PASSWORD", "LITELLM_SALT_KEY", "REDIS_PASSWORD"):
            self.assertRegex(upgraded, name + r"=[a-f0-9]{64}")
        self.run_stack("init-db")
        self.assertEqual(upgraded, self.env_file.read_text())

    def test_profiles_only_publish_gateway_and_pin_images(self):
        for mode, prefix in (("official", r"^docker[.]io/"), ("dhi", r"^dhi[.]io/")):
            for profile in ("opc", "enterprise"):
                with self.subTest(mode=mode, profile=profile):
                    config = self.render(profile, mode=mode)
                    services = config["services"]
                    expected = {"redis", "inference", "litellm", "postgres", "postgres-init", "litellm-migrate"}
                    if profile == "enterprise":
                        expected.update({"inference-reasoning", "inference-embedding", "inference-reranking"})
                    self.assertEqual(set(services), expected)
                    self.assertNotIn("ports", services["inference"])
                    self.assertEqual(services["litellm"]["ports"][0]["host_ip"], "127.0.0.1")
                    self.assertTrue(config["networks"]["inference"]["internal"])
                    self.assertEqual(set(services["inference"]["networks"]), {"inference"})
                    for name, service in services.items():
                        database = name in ("postgres", "postgres-init")
                        image_prefix = (r"^(docker[.]io/library/)?postgres:19[.]0-trixie"
                                        if database else prefix)
                        self.assertRegex(service["image"], image_prefix + r".*@sha256:[a-f0-9]{64}$")
                        expected_user = "999:999" if database else (
                            "999:999" if (mode == "official" and name == "redis") else
                            "2000:0" if (mode == "official" and (
                                name.startswith("inference-") or
                                (profile == "enterprise" and name == "inference"))) else
                            "65532:65532"
                        )
                        self.assertEqual(service["user"], expected_user)
                        self.assertEqual(service["cap_drop"], ["ALL"])
                        self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
                    python = "/app/.venv/bin/python" if mode == "official" else "/opt/litellm/bin/python"
                    self.assertEqual(services["litellm"]["healthcheck"]["test"][1], python)
                    self.assertEqual(services["litellm-migrate"]["entrypoint"],
                                     ["/app/.venv/bin/litellm" if mode == "official" else "/usr/bin/litellm"])
                    if profile == "opc":
                        self.assertEqual(services["inference"]["healthcheck"]["test"][1], "/usr/bin/ollama")
                    else:
                        vllm_python = "/usr/bin/python3" if mode == "official" else "/opt/venv/bin/python"
                        self.assertEqual(services["inference"]["healthcheck"]["test"][1], vllm_python)

    def test_image_lock_pins_index_digests_and_minio(self):
        lock = (ROOT / "deploy/compose/images.lock.env").read_text()
        images = dict(
            line.split("=", 1)
            for line in lock.splitlines()
            if line and not line.startswith("#")
        )
        self.assertTrue(images)
        for name, reference in images.items():
            with self.subTest(image=name):
                self.assertRegex(name, r"^[A-Z0-9_]+_IMAGE$")
                self.assertRegex(reference, r"@sha256:[a-f0-9]{64}$")
                self.assertNotIn(":latest", reference)
        for key in ("LITELLM", "OLLAMA", "VLLM", "REDIS", "LANGFUSE", "LANGFUSE_WORKER",
                    "CLICKHOUSE", "MOONSHOT_BUILD", "MOONSHOT_RUNTIME"):
            self.assertIn("OFFICIAL_" + key + "_IMAGE", images)
            self.assertIn("DHI_" + key + "_IMAGE", images)
            self.assertRegex(images["OFFICIAL_" + key + "_IMAGE"], r"^docker[.]io/[^@]+@sha256:[a-f0-9]{64}$")
            self.assertRegex(images["DHI_" + key + "_IMAGE"], r"^dhi[.]io/[^@]+@sha256:[a-f0-9]{64}$")
        self.assertRegex(images["OFFICIAL_LITELLM_IMAGE"], r"^docker[.]io/litellm/litellm:v1[.]115[.]1@sha256:")
        self.assertRegex(images["DHI_LITELLM_IMAGE"], r"^dhi[.]io/litellm:1[.]115[.]1-debian13@sha256:")
        self.assertRegex(images["POSTGRES_IMAGE"], r"^(docker[.]io/library/)?postgres:19[.]0-trixie@sha256:")
        self.assertRegex(images["MINIO_IMAGE"], r"^cgr[.]dev/chainguard/minio@sha256:[a-f0-9]{64}$")
        for profile in ("opc", "enterprise"):
            services = self.render(profile, mode="official")["services"]
            self.assertEqual(services["litellm"]["image"], images["OFFICIAL_LITELLM_IMAGE"])
            self.assertEqual(services["litellm-migrate"]["image"], images["OFFICIAL_LITELLM_IMAGE"])
            self.assertEqual(services["postgres"]["image"], images["POSTGRES_IMAGE"])
            self.assertEqual(services["postgres-init"]["image"], images["POSTGRES_IMAGE"])
            dhi = self.render(profile, mode="dhi")["services"]
            self.assertEqual(dhi["litellm"]["image"], images["DHI_LITELLM_IMAGE"])
            self.assertEqual(dhi["redis"]["image"], images["DHI_REDIS_IMAGE"])

    def test_provisioning_egress_is_opt_in_and_only_for_inference(self):
        for profile in ("opc", "enterprise"):
            with self.subTest(profile=profile):
                config = self.render(profile, online=True)
                self.assertEqual(set(config["services"]["inference"]["networks"]),
                                 {"inference", "provisioning"})
                self.assertNotIn("provisioning", config["services"]["litellm"]["networks"])

    def test_backend_routing_matches_the_selected_server(self):
        opc = self.render("opc")["services"]
        enterprise = self.render("enterprise")["services"]
        self.assertEqual(opc["litellm"]["environment"]["INFERENCE_API_BASE"], "http://inference:11434")
        self.assertTrue(opc["litellm"]["environment"]["INFERENCE_MODEL"].startswith("ollama_chat/"))
        self.assertEqual(enterprise["litellm"]["environment"]["INFERENCE_API_BASE"], "http://inference:8000/v1")
        self.assertEqual(enterprise["litellm"]["environment"]["INFERENCE_API_KEY"],
                         enterprise["inference"]["environment"]["VLLM_API_KEY"])
        self.assertNotIn("deploy", opc["inference"])
        devices = enterprise["inference"]["deploy"]["resources"]["reservations"]["devices"]
        self.assertEqual(devices[0]["capabilities"], ["gpu"])

    def test_catalogue_workers_and_routes(self):
        opc = self.render("opc")
        gateway = opc["services"]["litellm"]["environment"]
        self.assertEqual(gateway["EMBEDDING_ROUTE"], "ollama/qwen3-embedding:0.6b")
        self.assertEqual(gateway["REASONING_ROUTE"], "ollama_chat/qwen3:1.7b")
        self.assertEqual(gateway["GEMMA_ROUTE"], "ollama_chat/gemma4:e2b-it-qat")
        self.assertEqual(gateway["GEMMA_TYPE"], "chat")
        self.assertEqual(opc["services"]["inference"]["environment"]["OLLAMA_MAX_LOADED_MODELS"], "1")
        self.assertEqual(int(opc["services"]["inference"]["mem_limit"]), 5500 * 1024**2)
        self.assertNotIn("RERANKING_ROUTE", gateway)
        self.assertEqual(opc["configs"]["routes"]["content"].count("http://inference:11434"), 3)
        self.env["VLLM_EMBEDDING_MODEL"] = "custom/embed"
        for online in (True, False):
            config = self.render("enterprise", online)
            services = config["services"]
            gateway = services["litellm"]
            self.assertEqual(gateway["environment"]["EMBEDDING_ROUTE"], "openai/custom/embed")
            self.assertTrue(gateway["environment"]["RERANKING_ROUTE"].startswith("hosted_vllm/"))
            for index, name in enumerate(("reasoning", "embedding", "reranking"), 1):
                service = "inference-" + name
                worker = services[service]
                self.assertNotIn("ports", worker)
                self.assertEqual(set(worker["networks"]), {"inference", "provisioning"} if online else {"inference"})
                self.assertEqual(worker["environment"]["HF_HUB_OFFLINE"], str(int(not online)))
                self.assertEqual(worker["command"][0], gateway["environment"][name.upper() + "_MODEL"])
                self.assertEqual("pooling" in worker["command"], name != "reasoning")
                self.assertEqual(gateway["depends_on"][service]["condition"], "service_healthy")
                devices = worker["deploy"]["resources"]["reservations"]["devices"]
                self.assertEqual(devices[0]["device_ids"], [str(index)])
                self.assertIn("http://" + service + ":8000", config["configs"]["routes"]["content"])

    def test_custom_catalogue_removal_and_gpu_collision(self):
        path = Path(self.temp.name) / "models.json"
        self.env["LLMOPS_CATALOGUE"] = str(path)
        path.write_text('{"opc": {}, "enterprise": {}}')
        self.assertNotIn("inference-embedding", self.render("enterprise")["services"])
        self.assertEqual(self.render("opc")["services"]["litellm"]["environment"]["EXTRA_ROUTES"], "")
        entry = {"model": "custom/id", "type": "embedding", "gpus": ["0"]}
        path.write_text(json.dumps({"enterprise": {"custom": entry}}))
        self.assertNotEqual(self.run_stack("enterprise", "config", "--quiet", check=False).returncode, 0)
        entry["gpus"] = ["2", "3"]
        path.write_text(json.dumps({"enterprise": {"custom": entry}}))
        self.assertIn("inference-custom", self.render("enterprise")["services"])

    def test_pg19_separates_old_data_and_blocks_unmigrated_environments(self):
        services = self.render("opc")["services"]
        self.assertEqual(services["postgres"]["volumes"][0]["source"], "postgres19-data")
        self.assertEqual(services["postgres-init"]["environment"]["POSTGRES19_READY"], "1")
        self.env.pop("POSTGRES19_READY", None)
        self.env_file.write_text(self.env_file.read_text().replace("POSTGRES19_READY=1", ""))
        self.assertEqual(self.render("opc")["services"]["postgres-init"]["environment"]["POSTGRES19_READY"], "0")
        script = ROOT / "llmops/routing/litellm/postgres-init.sh"
        result = subprocess.run(["sh", str(script)], env={}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("migration required", result.stderr)

    def test_redis_is_private_authenticated_and_scoped_to_coordination(self):
        for profile in ("opc", "enterprise"):
            config = self.render(profile, online=True)
            services = config["services"]
            redis = services["redis"]
            gateway = services["litellm"]
            self.assertTrue(config["networks"]["coordination"]["internal"])
            self.assertEqual(set(redis["networks"]), {"coordination"})
            self.assertNotIn("ports", redis)
            self.assertEqual(int(redis["mem_limit"]), 256 * 1024**2)
            self.assertEqual(redis["healthcheck"]["test"], ["CMD", "redis-cli", "-e", "ping"])
            self.assertEqual(gateway["depends_on"]["redis"]["condition"], "service_healthy")
            password = redis["environment"]["REDISCLI_AUTH"]
            self.assertRegex(password, r"^[a-f0-9]{64}$")
            self.assertTrue(password == gateway["environment"]["REDIS_PASSWORD"])
            self.assertTrue(password not in str(redis["command"]))
            self.assertTrue(password in config["configs"]["redis-conf"]["content"])
            for name, service in services.items():
                if name not in ("redis", "litellm"):
                    self.assertNotIn("coordination", service["networks"])
                    self.assertTrue(password not in str(service))
            routes = config["configs"]["routes"]["content"]
            self.assertIn("coordination_redis:", routes)
            self.assertIn("password: os.environ/REDIS_PASSWORD", routes)
            self.assertIn("  cache: " + ("true" if profile == "opc" else "false"), routes)
            self.assertIn("mode: default_on", routes)
            self.assertIn("cache_policy.handler", routes)
            self.assertTrue(password not in routes)

    def test_cache_switches_and_ttls_override_independently(self):
        self.env.update(OPC_RESPONSE_CACHE="false", ENTERPRISE_RESPONSE_CACHE="true",
                        CHAT_CACHE_TTL="0", EMBEDDING_CACHE_TTL="120")
        for profile, flag in (("opc", "false"), ("enterprise", "true")):
            config = self.render(profile)
            self.assertIn("  cache: " + flag, config["configs"]["routes"]["content"])
            gateway = config["services"]["litellm"]["environment"]
            self.assertEqual(gateway["CHAT_CACHE_TTL"], "0")
            self.assertEqual(gateway["EMBEDDING_CACHE_TTL"], "120")

    def test_missing_redis_password_blocks_startup(self):
        self.env.pop("REDIS_PASSWORD", None)
        lines = self.env_file.read_text().splitlines(keepends=True)
        self.env_file.write_text("".join(line for line in lines if not line.startswith("REDIS_PASSWORD=")))
        self.assertNotEqual(self.run_stack("opc", "config", "--quiet", check=False).returncode, 0)

    def test_missing_master_key_fails_closed(self):
        self.env_file.write_text("VLLM_API_KEY=test-only-key\n")
        self.assertNotEqual(self.run_stack("opc", "config", "--quiet", check=False).returncode, 0)

    def test_project_override_isolates_networks_and_volumes(self):
        self.env["LLMOPS_PROJECT_NAME"] = "sovereignai-ci-42"
        config = self.render("opc")
        self.assertEqual(config["name"], "sovereignai-ci-42")
        shared = config["volumes"].pop("ollama-models")
        self.assertTrue(shared["external"])
        self.assertTrue(all(v["name"].startswith("sovereignai-ci-42_") for v in config["volumes"].values()))
        self.env["LLMOPS_PROJECT_NAME"] = "another-branch"
        self.assertEqual(self.render("opc")["volumes"]["ollama-models"], shared)
        self.assertTrue(all(v["name"].startswith("sovereignai-ci-42_") for v in config["networks"].values()))

    def test_invalid_project_name_is_rejected(self):
        self.env["LLMOPS_PROJECT_NAME"] = "Invalid/Name"
        result = self.run_stack("opc", "config", "--quiet", check=False)
        self.assertNotEqual(result.returncode, 0)

    def test_doctor_reports_an_unavailable_daemon_without_credentials(self):
        binary = Path(self.temp.name) / "docker"
        binary.write_text('#!/bin/sh\nif [ "$1" = info ]; then exit 7; fi\nexit 0\n')
        binary.chmod(0o755)
        self.env["PATH"] = self.temp.name + os.pathsep + os.environ["PATH"]
        result = self.run_stack("opc", "doctor", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker engine", result.stderr)
        for line in self.env_file.read_text().splitlines():
            if line.startswith("LITELLM_MASTER_KEY="):
                self.assertNotIn(line.split("=", 1)[1], result.stdout + result.stderr)

    def test_database_is_private_and_migrations_gate_gateway_startup(self):
        for profile in ("opc", "enterprise"):
            with self.subTest(profile=profile):
                config = self.render(profile)
                services = config["services"]
                self.assertTrue(config["networks"]["database"]["internal"])
                self.assertNotIn("ports", services["postgres"])
                self.assertEqual(set(services["postgres"]["networks"]), {"database", "l3-link"})
                self.assertTrue(config["networks"]["l3-link"]["internal"])
                self.assertEqual(
                    {name for name, service in services.items() if "l3-link" in service["networks"]},
                    {"litellm", "postgres"},
                )
                self.assertNotIn("database", services["inference"]["networks"])
                gateway = services["litellm"]
                migration = services["litellm-migrate"]
                self.assertNotIn("POSTGRES_PASSWORD", gateway["environment"])
                self.assertEqual(gateway["depends_on"]["litellm-migrate"]["condition"], "service_completed_successfully")
                self.assertEqual(migration["depends_on"]["postgres"]["condition"], "service_healthy")
                self.assertEqual(migration["depends_on"]["postgres-init"]["condition"], "service_completed_successfully")
                self.assertEqual(gateway["environment"]["DISABLE_SCHEMA_UPDATE"], "true")
                self.assertEqual(migration["environment"]["DISABLE_SCHEMA_UPDATE"], "false")
                self.assertEqual(gateway["environment"]["LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS"], "true")
                self.assertEqual(gateway["environment"]["DATABASE_URL"], migration["environment"]["DATABASE_URL"])
                self.assertIn("postgresql://litellm:", gateway["environment"]["DATABASE_URL"])
                for secret in ("POSTGRES_PASSWORD", "LITELLM_DB_PASSWORD", "LITELLM_SALT_KEY", "REDIS_PASSWORD"):
                    self.assertIn(secret+"=", self.env_file.read_text())


if __name__ == "__main__":
    unittest.main()
