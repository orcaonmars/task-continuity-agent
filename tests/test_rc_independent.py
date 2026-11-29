"""Independent release-candidate checks for truthful provider usage accounting."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import supervision as sv


class ReportedUsage(unittest.TestCase):
    def test_partial_provider_usage_does_not_invent_output_or_total(self):
        meter = sv.UsageMeter()
        meter.add({"prompt_tokens": 19})
        result = meter.as_dict()
        self.assertEqual(result["prompt_tokens"], 19)
        self.assertIsNone(result["completion_tokens"])
        self.assertIsNone(result["total_tokens"])
        merged = sv.merge_usage([result])
        self.assertIsNone(merged["completion_tokens"])
        self.assertIsNone(merged["total_tokens"])

    def test_reported_zero_is_not_the_same_as_missing(self):
        meter = sv.UsageMeter()
        meter.add({"prompt_tokens": 0, "completion_tokens": 0})
        result = meter.as_dict()
        self.assertEqual(result["prompt_tokens"], 0)
        self.assertEqual(result["completion_tokens"], 0)
        self.assertEqual(result["total_tokens"], 0)
        missing = sv.UsageMeter()
        missing.add(None)
        self.assertIsNone(missing.as_dict()["completion_tokens"])
