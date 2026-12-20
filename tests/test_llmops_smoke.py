"""Exercise the acceptance probe against a local HTTP server, without model downloads."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import threading
import unittest
from unittest.mock import patch

from llmops.scripts.smoke import pull_models, verify, verify_database, verify_route


class SmokeProbeTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, MODEL_NAME="qwen3.5:2b", EXTRA_ROUTES="")
        env.start()
        self.addCleanup(env.stop)

    def serve(self, *, open_access=False, empty_completion=False, invalid_key_error=None):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if not open_access and self.headers.get("Authorization") != "Bearer test-key":
                    if self.headers.get("Authorization") and invalid_key_error:
                        self.send_response(400)
                        self.end_headers()
                        self.wfile.write(json.dumps({"error": {"type": invalid_key_error}}).encode())
                        return
                    self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{"id": "qwen3.5:2b"}]}).encode())

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if payload["model"] != "qwen3.5:2b":
                    self.send_error(400)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"choices": [] if empty_completion else [
                    {"message": {"role": "assistant", "content": "Hello"}}
                ]}).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_model_cache_hit_and_error_never_pull(self):
        with patch("llmops.scripts.smoke.urlopen") as pull, patch("llmops.scripts.smoke.request") as check:
            check.return_value = (200, b"")
            pull_models()
            check.return_value = (503, b"")
            with self.assertRaises(RuntimeError):
                pull_models()
            pull.assert_not_called()

    def test_catalogue_provisioning_and_endpoint_selection(self):
        models = ["qwen3.5:2b", "qwen3:1.7b", "qwen3-embedding:0.6b", "gemma4:e2b-it-qat"]
        with patch.dict(os.environ, EXTRA_ROUTES="reasoning,embedding,gemma",
                        INFERENCE_MODEL="ollama_chat/" + models[0], GEMMA_TYPE="chat", GEMMA_MODEL=models[3],
                        REASONING_TYPE="reasoning", REASONING_MODEL=models[1],
                        EMBEDDING_TYPE="embedding", EMBEDDING_MODEL=models[2]):
            with patch("llmops.scripts.smoke.request", return_value=(404, b"")), patch("llmops.scripts.smoke.urlopen", side_effect=[
                io.BytesIO(b'{"status":"success"}') for _ in models
            ]) as pull:
                pull_models()
                self.assertEqual([json.loads(c.args[0].data)["model"] for c in pull.call_args_list], models)
            listing = json.dumps({"data": [{"id": m} for m in models]}).encode()
            chat = (200, b'{"choices":[{"message":{"content":"ok"}}]}')
            with patch("llmops.scripts.smoke.request", side_effect=[
                (401, b""), (403, b""), (200, listing), chat, chat,
                (200, b'{"data":[{"embedding":[0.5]}]}'), chat
            ]) as request:
                verify("http://gateway", "test-key")
                calls = request.call_args_list[3:]
                self.assertEqual([c.args[3]["model"] for c in calls], models)
                self.assertEqual([c.args[1] for c in calls], ["/v1/chat/completions"] * 2 + ["/v1/embeddings", "/v1/chat/completions"])
                for call in calls:
                    if call.args[1] == "/v1/chat/completions":
                        self.assertIs(call.args[3]["think"], False)
                        self.assertEqual(call.args[3]["max_tokens"], 32)
                    else:
                        self.assertNotIn("think", call.args[3])

    def test_enterprise_chat_keeps_provider_defaults(self):
        with patch.dict(os.environ, INFERENCE_MODEL="openai/model"), patch(
            "llmops.scripts.smoke.request", return_value=(200, b'{"choices":[{"message":{"content":"ok"}}]}')
        ) as request:
            verify_route("http://gateway", "test-key", "reasoning", "model")
            self.assertNotIn("think", request.call_args.args[3])
            self.assertEqual(request.call_args.args[3]["max_tokens"], 256)

    def test_rerank_and_empty_results(self):
        with patch("llmops.scripts.smoke.request", side_effect=[
            (200, b'{"results":[{"index":0}]}'), (200, b'{"results":[]}'),
            (200, b'{"data":[{"embedding":[]}]}')
        ]) as request:
            verify_route("http://gateway", "test-key", "rerank", "ranker")
            self.assertEqual(request.call_args.args[1], "/v1/rerank")
            for kind in ("rerank", "embedding"):
                with self.assertRaises(RuntimeError):
                    verify_route("http://gateway", "test-key", kind, "model")

    def test_authenticated_route_and_completion_pass(self):
        verify(self.serve(), "test-key")

    def test_probe_rejects_an_unauthenticated_gateway(self):
        with self.assertRaisesRegex(RuntimeError, "authentication"):
            verify(self.serve(open_access=True), "test-key")

    def test_probe_rejects_missing_completion(self):
        with self.assertRaisesRegex(RuntimeError, "completion"):
            verify(self.serve(empty_completion=True), "test-key")

    def test_database_error_is_not_mistaken_for_auth_rejection(self):
        with self.assertRaisesRegex(RuntimeError, "authentication"):
            verify(self.serve(invalid_key_error="no_db_connection"), "test-key")

    def test_unrelated_bad_request_is_not_mistaken_for_auth_rejection(self):
        with self.assertRaisesRegex(RuntimeError, "authentication"):
            verify(self.serve(invalid_key_error="invalid_request"), "test-key")

    def test_database_probe_requires_a_connected_database(self):
        with patch("llmops.scripts.smoke.request", return_value=(200, b'{"db":"Not connected"}')):
            with self.assertRaisesRegex(RuntimeError, "database"):
                verify_database("http://gateway", "test-key")

    def test_database_probe_deletes_temporary_key_when_inference_fails(self):
        with patch("llmops.scripts.smoke.request", side_effect=[
            (200, b'{"db":"connected"}'), (200, b'{"key":"sk-temporary"}'), (200, b'{}')
        ]) as request, patch("llmops.scripts.smoke.verify", side_effect=RuntimeError("inference failed")):
            with self.assertRaisesRegex(RuntimeError, "inference failed"):
                verify_database("http://gateway", "test-key")
            self.assertEqual(request.call_args_list[1].args[3]["models"], ["qwen3.5:2b"])
            self.assertEqual(request.call_args.args[1], "/key/delete")
            self.assertEqual(request.call_args.args[3], {"keys": ["sk-temporary"]})
