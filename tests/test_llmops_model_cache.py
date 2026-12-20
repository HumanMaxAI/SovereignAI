import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from llmops.scripts.model_cache import override, select

ROOT = Path(__file__).resolve().parents[1]


class ModelCacheTest(unittest.TestCase):
    def test_direct_reuse_no_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            legacy = root / "legacy"
            models = legacy / "old_ollama-data/.ollama/models"
            shared = root / "shared"
            manifest = models / "manifests/registry.ollama.ai/library/chat/2b"
            manifest.parent.mkdir(parents=True)
            digest = "sha256:" + "a" * 64
            blob = models / "blobs" / digest.replace(":", "-")
            blob.parent.mkdir()
            manifest.write_text(json.dumps({"config": {"digest": digest, "size": 3}, "layers": []}))
            blob.write_bytes(b"a")
            self.assertIsNone(select(shared, legacy, ["chat:2b"]))
            blob.write_bytes(b"abc")
            before = list(root.rglob("*"))
            chosen = select(shared, legacy, ["chat:2b"])
            self.assertEqual(chosen, "old_ollama-data")
            self.assertEqual(before, list(root.rglob("*")))
            self.assertFalse(shared.exists())
            self.assertEqual(override(None), {})

    def test_compose_mounts_only_model_subdirectory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlay.json"
            path.write_text(json.dumps(override("old_ollama-data")))
            env = dict(os.environ, LLMOPS_ENV_FILE=tmp + "/test.env")
            stack = ROOT / "llmops/stack.sh"
            subprocess.check_call([stack, "init"], env=env, stdout=subprocess.DEVNULL)
            result = subprocess.check_output([stack, "opc", "-f", str(path), "config",
                                              "--format", "json"], env=env)
            config = json.loads(result)
            mounts = config["services"]["inference"]["volumes"]
            self.assertEqual(len(mounts), 2)
            self.assertEqual(next(v for v in mounts if v["target"] == "/models")["volume"]["subpath"],
                             ".ollama/models")
            self.assertEqual(config["volumes"]["ollama-models"]["name"], "old_ollama-data")
