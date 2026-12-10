from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from mediahub.ai import ModelConfig, evidence, generate
from mediahub.metrics import Store
from mediahub.report import build_report


class AIReportTest(unittest.TestCase):
    def test_aggregate_only_and_explicit_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "metrics.db")
            a = datetime(2026, 12, 1, tzinfo=timezone.utc)
            b = datetime(2026, 12, 2, tzinfo=timezone.utc)
            store.observe("douyin", "private-account", "private-video", a, {"plays": 10}, "source")
            store.observe("douyin", "private-account", "private-video", b, {"plays": 30}, "source")
            r = build_report(store, a, b)
            self.assertNotIn("private-", json.dumps(evidence(r)))
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"message": {"content": "运营报告"}}]
            }).encode()
            with patch("mediahub.ai.build_opener") as opener:
                opener.return_value.open.return_value = response
                self.assertEqual(generate(r, ModelConfig("http://127.0.0.1:1234/v1","local")), "运营报告")
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "http://127.0.0.1:1234/v1/chat/completions")
                self.assertNotIn(b"private-", req.data)
                self.assertNotIn("reasoning_effort",json.loads(req.data))
                generate(r, ModelConfig("http://127.0.0.1:1234/v1","local","", "high","action"))
                payload=json.loads(opener.return_value.open.call_args.args[0].data)
                self.assertEqual(payload["reasoning_effort"],"high")
                self.assertIn("优先级",payload["messages"][0]["content"])
                with self.assertRaises(ValueError):
                    generate(r, ModelConfig("http://127.0.0.1:1234/v1","local","","invalid"))

    def test_single_snapshot_allows_cumulative_analysis_without_fabricating_growth(self):
        from mediahub.report import build_comparison
        from mediahub.ai import has_report_metrics
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"metrics.db")
            start=datetime(2026,12,7,tzinfo=timezone.utc)
            end=datetime(2026,12,10,tzinfo=timezone.utc)
            store.observe("douyin","private-account","private-work",end,{"plays":123},"official")
            report=build_comparison(store,start,end,weekly_now=end)
            self.assertTrue(has_report_metrics(report))
            self.assertEqual(report["totals"]["plays"]["end"],123)
            self.assertIsNone(report["totals"]["plays"]["delta"])
            response=MagicMock()
            response.__enter__.return_value.read.return_value=json.dumps({
                "choices":[{"message":{"content":"累计播放123，周增量未知。"}}]}).encode()
            with patch("mediahub.ai.build_opener") as opener:
                opener.return_value.open.return_value=response
                result=generate(report,ModelConfig("http://127.0.0.1:1234/v1","local"))
                self.assertIn("周增量未知",result)
                payload=json.loads(opener.return_value.open.call_args.args[0].data)
                data=json.loads(payload["messages"][1]["content"])
                self.assertIsNone(data["weekly"]["previous"]["totals"]["plays"]["end"])
                self.assertEqual(data["weekly"]["current"]["totals"]["plays"]["end"],123)
                self.assertNotIn("private-account",json.dumps(data))
                self.assertNotIn("private-work",json.dumps(data))
            empty=build_report(store,start,end,"xhs")
            self.assertFalse(has_report_metrics(empty))
            with self.assertRaisesRegex(ValueError,"no valid observations available"):
                generate(empty,ModelConfig("http://127.0.0.1:1234/v1","local"))

    def test_insecure_remote_rejected(self):
        with self.assertRaises(ValueError):
            ModelConfig("http://example.com/v1", "model").endpoint()
        self.assertEqual(ModelConfig("https://example.com/v1", "model").endpoint(),
                         "https://example.com/v1/chat/completions")
