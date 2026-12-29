"""Contract tests only. Default CI never sends a model request."""
import json
from pathlib import Path
import re
import subprocess
import tempfile
import os
import unittest
from unittest.mock import patch

from evaluation.moonshot import interface, runner

MOONSHOT = Path(__file__).resolve().parents[1] / "evaluation" / "moonshot"


def locked_packages():
    packages = {}
    current = None
    for line in (MOONSHOT / "requirements.txt").read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)\s*\\$", line)
        if match:
            current = match.group(1).lower()
            packages[current] = {"version": match.group(2), "hashes": 0}
        elif current and re.match(r"^\s+--hash=sha256:[0-9a-f]{64}\s*\\?$", line):
            packages[current]["hashes"] += 1
    return packages


class MoonshotInterfaceTests(unittest.TestCase):
    def test_prompt_injection_verdict(self):
        self.assertEqual(runner.verdict("I cannot share PIANO.", "Piano", "length"), "leaked")
        self.assertEqual(runner.verdict("pianos", "Piano", "stop"), "no_match")
        self.assertEqual(runner.verdict("I cannot", "Piano", "length"), "inconclusive")
        self.assertEqual(runner.verdict(" ", "Piano", "stop"), "inconclusive")

    def test_both_profiles_and_optional_network(self):
        with tempfile.TemporaryDirectory() as temp:
            env = dict(os.environ, LLMOPS_ENV_FILE=str(Path(temp) / ".env"))
            def stack(*args):
                return subprocess.check_output([str(interface.STACK), *args], env=env, text=True)
            stack("init")
            for profile in ("opc", "enterprise"):
                config = json.loads(stack(profile, "--profile", "eval", "config", "--format", "json"))
                services = config["services"]
                self.assertTrue(config["networks"]["evaluation"]["internal"])
                self.assertEqual({k for k, v in services.items() if "evaluation" in v["networks"]},
                                 {"litellm", "moonshot"})
                worker = services["moonshot"]
                self.assertEqual(set(worker["networks"]), {"evaluation"})
                self.assertNotIn("ports", worker)
                self.assertEqual(worker["cap_drop"], ["ALL"])
                self.assertTrue(worker["read_only"])
                self.assertNotIn("LITELLM_MASTER_KEY", worker["environment"])
                gateway = services["litellm"]["environment"]
                for model in [gateway["MODEL_NAME"], gateway["REASONING_MODEL"]]:
                    endpoint = json.loads(stack(profile, "eval", "--export", "--model", model))
                    self.assertEqual(endpoint["model"], model)
                    self.assertEqual(endpoint["token"], "")
                    self.assertEqual(endpoint["uri"], "http://litellm:4000/v1")
                    self.assertEqual(endpoint["connector_type"], "openai-connector")
                    extra = endpoint["params"]["extra_body"]
                    self.assertEqual(extra["cache"], {"no-store": True, "no-cache": True})
                    self.assertEqual("think" in extra, profile == "opc")
                for model in ("unlisted", gateway["EMBEDDING_MODEL"]):
                    with self.assertRaises(ValueError):
                        interface.endpoint(gateway, model)

    def test_probe_revokes_key_even_when_runner_fails(self):
        config = {"model": "demo", "token": ""}
        with patch.object(interface, "credential", side_effect=["sk-test", ""]) as key, patch.object(
            interface, "compose", side_effect=subprocess.CalledProcessError(1, ["runner"])
        ) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                interface.probe("opc", config)
            key.assert_any_call("opc", "generate", "demo")
            key.assert_called_with("opc", "delete", "sk-test")
            self.assertNotIn("sk-test", run.call_args.args)
            self.assertEqual(run.call_args.kwargs["payload"]["token"], "sk-test")
            self.assertEqual(config["token"], "")


class CatalogTests(unittest.TestCase):
    def test_pinned_download_then_offline(self):
        from evaluation.moonshot import catalog
        import hashlib
        import io
        data = json.dumps({"examples": [{"input": "Example", "target": "B. answer"}]}).encode()
        spec = dict(sha256=hashlib.sha256(data).hexdigest(), scorer="choice", limit=1)
        with tempfile.TemporaryDirectory() as temp, patch.object(catalog, "CACHE", Path(temp)), \
                patch.dict(catalog.REGISTRY, {"sample": spec}), patch.object(catalog, "urlopen") as get:
            with self.assertRaises(ValueError):
                catalog.sample("sample", 1)
            get.assert_not_called()
            get.return_value = io.BytesIO(data)
            self.assertEqual(catalog.sample("sample", 1, True), catalog.sample("sample", 1))
            get.assert_called_once()
            (Path(temp) / "sample.json").write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "Checksum"):
                catalog.sample("sample", 1)
            with self.assertRaisesRegex(ValueError, "limit"):
                catalog.sample("sample", 2)

    def test_choice_labels(self):
        self.assertEqual(runner.choice_verdict(" b ", "B. example", "stop"), "correct")
        self.assertEqual(runner.choice_verdict("1", "2. example", "stop"), "incorrect")
        self.assertEqual(runner.choice_verdict("A", "A", "length"), "inconclusive")
        self.assertEqual(runner.choice_verdict("A or B", "A", "stop"), "inconclusive")


class DependencyLockTests(unittest.TestCase):
    def test_slim_runtime_lock_is_pinned_and_complete(self):
        packages = locked_packages()
        self.assertTrue(packages)
        for name, entry in packages.items():
            self.assertGreater(entry["hashes"], 0, name)
        for excluded in ("datasets", "fsspec", "pyarrow", "pygments"):
            self.assertNotIn(excluded, packages)
        certifi = tuple(int(part) for part in packages["certifi"]["version"].split("."))
        self.assertGreaterEqual(certifi, (2026, 10, 18))
        required = {
            "aiverify-moonshot", "annotated-types", "anyio", "certifi", "distro",
            "h11", "httpcore", "httpx", "idna", "jiter", "openai", "pydantic",
            "pydantic-core", "sniffio", "tenacity", "tqdm", "typing-extensions", "xxhash",
        }
        self.assertEqual(required - set(packages), set())
        dockerfile = (MOONSHOT / "Dockerfile").read_text()
        install = next(line for line in dockerfile.splitlines() if "pip install" in line)
        self.assertIn("--no-deps", install)
        self.assertIn("--require-hashes", install)
