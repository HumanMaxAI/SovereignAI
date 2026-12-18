import io
import os
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from llmops.scripts import smoke

with patch.dict(sys.modules, {"smoke": smoke, "litellm.integrations.custom_logger": SimpleNamespace(CustomLogger=object)}):
    from llmops.scripts import benchmark
    from llmops.routing.litellm.cache_policy import cache_options


class CachePolicyTests(unittest.TestCase):
    def setUp(self):
        self.auth = SimpleNamespace(api_key="test-key", team_id="team")
        env = patch.dict(os.environ, CHAT_CACHE_TTL="3600", EMBEDDING_CACHE_TTL="86400",
                         RESPONSE_CACHE_ENABLED="true")
        env.start()
        self.addCleanup(env.stop)

    def test_partition_and_ttl(self):
        chat = cache_options({"cache": {"namespace": "caller", "ttl": 99999}}, self.auth, "acompletion")
        self.assertEqual(chat["ttl"], 3600)
        self.assertEqual(cache_options({}, self.auth, "aembedding")["ttl"], 86400)
        self.assertNotIn("test-key", chat["namespace"])
        for auth in (SimpleNamespace(api_key="other", team_id="team"),
                     SimpleNamespace(api_key="test-key", team_id="other")):
            self.assertNotEqual(cache_options({}, auth, "acompletion")["namespace"], chat["namespace"])

    def test_sensitive_and_tool_bypass(self):
        for data in ({"stream": True}, {"metadata": {"sensitive": True}}, {"tools": [{}]},
                     {"messages": [{"role": "tool", "content": "example"}]},
                     {"cache": {"no-store": True}}, {"cache": {"no-cache": True}},
                     {"proxy_server_request": {"headers": {"cache-control": "private"}}}):
            self.assertEqual(cache_options(data, self.auth, "acompletion"), {"no-store": True, "no-cache": True})
        with patch.dict(os.environ, CHAT_CACHE_TTL="0"):
            self.assertTrue(cache_options({}, self.auth, "acompletion")["no-store"])
        with patch.dict(os.environ, RESPONSE_CACHE_ENABLED="false"):
            self.assertTrue(cache_options({"cache": {"use-cache": True}}, self.auth, "aembedding")["no-store"])


class BenchmarkTests(unittest.TestCase):
    def test_first_content_and_usage(self):
        events = io.BytesIO(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n'
                            b'data: {"choices":[{"delta":{"content":"hello"}}]}\n'
                            b'data: {"usage":{"completion_tokens":7}}\ndata: [DONE]\n')
        with patch.object(benchmark.time, "perf_counter", return_value=12):
            self.assertEqual(benchmark.read_stream(events, 10), (2, 7))
        with self.assertRaises(ValueError):
            benchmark.read_stream([], 10)

    def test_exclude_first_and_report_errors(self):
        args = SimpleNamespace(cache=False, concurrency=1, runs=3, batch=2)
        with patch.object(benchmark, "measure", side_effect=[
            (10, None, None), (0.2, None, None), (0.3, None, None), ValueError("private")
        ]):
            report = benchmark.benchmark("embedding", "embed", args)
        self.assertEqual(report["first_request_ms"], 10000)
        self.assertEqual(report["p50_ms"], 200)
        self.assertEqual(report["p95_ms"], 300)
        self.assertEqual(report["errors"], ["ValueError"])
