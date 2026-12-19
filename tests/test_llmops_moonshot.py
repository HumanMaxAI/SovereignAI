"""Contract tests only. Default CI never sends a model request."""
import json
from pathlib import Path
import subprocess
import tempfile
import os
import unittest
from unittest.mock import patch

from evaluation.moonshot import interface, runner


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
