import sys
import unittest
from pathlib import Path
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "evaluation"), *sys.path]):
    from lens import publish


class LensTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(scenario="#1", dataset="arc-easy", check="choice", verdict="correct",
                        revision=publish.catalog.REVISION, model="test")
        self.report = dict(type="moonshot", status="ok", results=[self.row])

    @patch.object(publish.catalog, "sample", return_value=[dict(input="Question", target="B. example")])
    def test_reference_is_not_model_output(self, sample):
        self.assertEqual(publish.prepare(self.report)[0]["expected"], "B")
        self.row["verdict"] = "inconclusive"
        with self.assertRaises(ValueError):
            publish.prepare(self.report)

    def test_only_conclusive_assertions(self):
        for verdict, code in [("correct", 1), ("no_match", 1), ("incorrect", 2), ("leaked", 2)]:
            row = dict(self.row, verdict=verdict)
            payload = publish.trace_payload(row, "agent", "v1", "ab"*16)
            resource = payload["resourceSpans"][0]
            self.assertEqual(resource["scopeSpans"][0]["spans"][0]["status"]["code"], code)
            self.assertNotIn("request_id", str(resource))
