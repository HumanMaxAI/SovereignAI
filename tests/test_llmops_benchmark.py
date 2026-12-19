import io
import json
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
            self.assertEqual(benchmark.read_stream(events, 10), (2, {"completion_tokens": 7}))
        with self.assertRaises(ValueError):
            benchmark.read_stream([], 10)

    def test_exclude_first_and_report_errors(self):
        args = SimpleNamespace(cache=False, concurrency=1, runs=3, batch=2, think=False)
        with patch.object(benchmark, "measure", side_effect=[
            (10, None, {"total_tokens": 10}, None), (0.2, None, {"total_tokens": 2}, None),
            (0.3, None, {"total_tokens": 3}, None), ValueError("private")
        ]):
            report = benchmark.benchmark("embedding", "embed", args)
        self.assertEqual(report["usage"]["total_tokens"], 15)
        self.assertEqual(report["first_request_ms"], 10000)
        self.assertEqual(report["p50_ms"], 200)
        self.assertEqual(report["p95_ms"], 300)
        self.assertEqual(report["errors"], ["ValueError"])

    def test_default_suite_covers_all_models_and_continues_after_failure(self):
        routes = [("chat", "base"), ("reasoning", "reason"), ("embedding", "embed"),
                  ("chat", "alternate"), ("rerank", "rank")]
        calls = []

        def record(kind, model, args):
            calls.append((model, args.concurrency, args.batch, args.cache))
            return {"errors": ["HTTP 500"] if len(calls) == 1 else [], "first_error": None}

        with patch.object(benchmark, "catalogue", return_value=routes), patch.object(
            benchmark, "benchmark", side_effect=record
        ), patch("sys.stdout", new_callable=io.StringIO) as output, patch("sys.stderr", io.StringIO()):
            self.assertEqual(benchmark.main([]), 1)
        self.assertEqual(len(calls), 14)
        self.assertIn(("embed", 2, 2, False), calls)
        self.assertIn(("reason", 1, 1, True), calls)
        self.assertEqual(calls[-1], ("rank", 2, 1, False))
        summary = json.loads(output.getvalue().splitlines()[-1])["summary"]
        self.assertEqual(summary["passed"], 13)
        self.assertEqual(summary["failures"], [{"model": "base", "scenario": "single"}])

    def test_single_scenario_override(self):
        with patch.object(benchmark, "catalogue", return_value=[("chat", "base")]), patch.object(
            benchmark, "benchmark", return_value={"errors": [], "first_error": None}
        ) as run, patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            self.assertEqual(benchmark.main(["--cache"]), 0)
            run.assert_called_once()
            self.assertTrue(run.call_args.args[2].cache)
