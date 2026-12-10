import json
import tempfile
import unittest
from datetime import datetime,timezone,timedelta
from pathlib import Path

from mediahub.ai import ModelConfig
from mediahub.history import History,markdown_bytes
from mediahub.metrics import Store
from mediahub.report import build_comparison


class ManualAIReportTest(unittest.TestCase):
    def test_frozen_evidence_and_idempotent_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            store=Store(root/"metrics.sqlite")
            start=datetime(2026,12,7,tzinfo=timezone.utc)
            end=datetime(2026,12,10,tzinfo=timezone.utc)
            store.observe("douyin","secret-account","secret-work",end,{"plays":123},"official")
            report=build_comparison(store,start,end,weekly_now=end)
            history=History(root/"reports.sqlite")
            task=history.prepare_manual(report,ModelConfig("https://secret-host.example/v1","private-model","secret-key",report_style="brief"))
            for secret in ("secret-account","secret-work","secret-host","secret-key","private-model"):
                self.assertNotIn(secret,task["prompt"])
            self.assertIn(task["request_id"],task["prompt"])
            self.assertIn("mediahub.report.v1",task["prompt"])
            self.assertIn("最多三条",task["prompt"])
            evidence=json.loads(task["prompt"].split("以下为本次冻结的匿名统计证据（JSON）：\n",1)[1])
            store.observe("douyin","secret-account","secret-work",end+timedelta(seconds=60),{"plays":999},"official")
            self.assertEqual(build_comparison(store,start,end+timedelta(seconds=60))["totals"]["plays"]["end"],999)
            # Simulate restart before importing the result.
            history=History(root/"reports.sqlite")
            payload={"schema":"mediahub.report.v1","request_id":task["request_id"],"markdown":"## 核心结论\n累计播放123。"}
            raw=json.dumps(payload,ensure_ascii=False)
            preview=history.preview_manual("```json\n"+raw+"\n```")
            self.assertEqual(preview["markdown"],payload["markdown"])
            self.assertFalse(preview["imported"])
            self.assertEqual(history.list(),[])
            record=history.import_manual("```json\n"+raw+"\n```")
            self.assertEqual(record["model"],"手动导入 AI")
            self.assertEqual(record["evidence"],evidence)
            self.assertEqual(record["evidence"]["totals"]["plays"]["end"],123)
            self.assertEqual(record["start"],task["start"])
            self.assertEqual(record["end"],task["end"])
            self.assertIn("累计播放123。",markdown_bytes(record).decode())
            self.assertEqual(history.import_manual(raw)["id"],record["id"])
            self.assertTrue(history.preview_manual(raw)["imported"])
            self.assertEqual(len(history.list()),1)
            payload["markdown"]="different"
            with self.assertRaises(ValueError):
                history.import_manual(json.dumps(payload))
            history.delete(record["id"])
            with self.assertRaises(ValueError):
                history.import_manual(raw)

    def test_invalid_or_unmatched_payload_does_not_create_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            history=History(Path(tmp)/"reports.sqlite")
            for raw in ("", "not json", "[]", "{}", json.dumps({"schema":"mediahub.report.v1","request_id":"a"*32,"markdown":"valid"}), json.dumps({"schema":"mediahub.report.v1","request_id":"a"*32,"markdown":""})):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    history.import_manual(raw)
            self.assertEqual(history.list(),[])

    def test_duplicate_json_fields_are_rejected(self):
        raw='{"schema":"mediahub.report.v1","request_id":"'+"a"*32+'","markdown":"first","markdown":"second"}'
        with self.assertRaisesRegex(ValueError,"回传格式无效"):
            History.parse_manual(raw)
