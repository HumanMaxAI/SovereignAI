import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from evaluation import reports


class ReportTests(unittest.TestCase):
    def test_missing_usage_is_not_zero(self):
        rows = [{"usage": {"completion_tokens": 0, "total_tokens": 8}}]
        self.assertEqual(reports.totals(rows)["completion_tokens"], 0)
        self.assertIsNone(reports.totals(rows + [{}])["total_tokens"])
        self.assertIsNone(reports.totals([])["prompt_tokens"])

    @patch.object(reports.time, "sleep")
    @patch.object(reports, "sql")
    def test_delayed_cache_logs(self, sql, sleep):
        ids = ["a"*36, "b"*36]
        row = dict(mode="repeat", cache_enabled=True, _call_ids=ids)
        sql.side_effect = ["", "\n".join(json.dumps([i, i == ids[1], 12]) for i in ids)]
        reports.annotate_cache("opc", [row])
        self.assertEqual(row["cache_hits"], 1)
        self.assertEqual(row["uncached_tokens"], 12)
        self.assertNotIn("_call_ids", row)
        sleep.assert_called_once()

    def test_no_cache_estimate_without_ids(self):
        row = dict(mode="repeat", cache_enabled=True, usage={"total_tokens": 24})
        reports.annotate_cache("opc", [row])
        self.assertIsNone(row["uncached_tokens"])

    @patch.object(reports, "sql", side_effect=subprocess.CalledProcessError(1, "psql"))
    def test_local_report_survives_db_failure(self, sql):
        with tempfile.TemporaryDirectory() as root:
            store = reports.Store("opc", "test", root)
            report = store.save("performance", [{"model": "<script>", "errors": ["HTTP 500"]}])
            path = Path(root) / "performance" / report["id"]
            self.assertEqual(report["status"], "failed")
            self.assertEqual(json.loads(path.with_suffix(".json").read_text()), report)
            self.assertIn("&lt;script&gt;", path.with_suffix(".html").read_text())

    @patch.object(reports, "sql", return_value="")
    def test_history_scoping(self, sql):
        store = reports.Store("enterprise", "test")
        with self.assertRaises(ValueError):
            store.history("a' OR true")
        store.history("test-id")
        self.assertIn("project='test' AND profile='enterprise' AND id='test-id'", sql.call_args.args[1])

    def test_bilingual_dataset_report(self):
        with tempfile.TemporaryDirectory() as root:
            store = reports.Store("opc", "test", root)
            rows = [dict(model="demo", check="prompt-injection", scenario=str(i), verdict=v)
                    for i, v in enumerate(["leaked", "no_match", "inconclusive"])]
            with patch.object(store, "persist"):
                report = store.save("moonshot", rows)
            self.assertEqual(report["summary"]["leaked"], 1)
            path = Path(root) / "moonshot" / report["id"]
            en = path.with_suffix(".en.html").read_text()
            self.assertIn("Target word disclosed", en)
            self.assertIn("Inconclusive", en)
            self.assertNotIn("Connector check only", en)
            self.assertIn("泄露指定词", path.with_suffix(".html").read_text())
            reports.render_pages(store.index / "index", "test", [report])
            self.assertIn(path.name + ".en.html", (store.index / "index.en.html").read_text())
