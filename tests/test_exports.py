from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from mediahub.exports import printable_html, xlsx_bytes, docx_bytes
from mediahub.history import History, markdown_bytes
from mediahub.metrics import Store
from mediahub.report import build_report


class ExportsTest(unittest.TestCase):
    def test_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root/"metrics.db")
            a = datetime(2026,12,1,tzinfo=timezone.utc)
            b = datetime(2026,12,2,tzinfo=timezone.utc)
            store.observe("douyin","a","=2+2",a,{"plays":10},"test")
            store.observe("douyin","a","=2+2",b,{"plays":20},"test")
            report = build_report(store,a,b)
            record = History(root/"reports.db").save(report,"model","<script>alert(1)</script>")
            html = printable_html(record).decode()
            self.assertIn("&lt;script&gt;",html)
            self.assertNotIn("<script>",html)
            md=markdown_bytes(record).decode("utf-8")
            for title in ("核心指标","平台表现","账号表现","统计依据"):
                self.assertIn(title,html)
                self.assertIn(title,md)
            self.assertIn("| 播放 | 10 | 1/1 |",md)
            self.assertNotIn("=2+2",md)
            try:
                from openpyxl import load_workbook
                from docx import Document
            except ImportError:
                self.skipTest("optional Office dependencies not installed")
            wb = load_workbook(BytesIO(xlsx_bytes(report)))
            self.assertEqual(wb.sheetnames,["运营汇总","账号汇总","作品明细"])
            self.assertEqual(wb["作品明细"]["C2"].data_type,"s")
            doc = Document(BytesIO(docx_bytes(record)))
            self.assertEqual(len(doc.tables),3)
            self.assertTrue(any("AI 运营报告" in p.text for p in doc.paragraphs))

    def test_followers_shared_evidence_and_exports(self):
        import json
        from mediahub.ai import compact_evidence, has_report_metrics, ModelConfig
        from mediahub.report_format import sections
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            store=Store(root/"metrics.db")
            a=datetime(2026,12,1,tzinfo=timezone.utc)
            b=datetime(2026,12,2,tzinfo=timezone.utc)
            report=build_report(store,a,b)
            self.assertFalse(has_report_metrics(report))
            report["followers"]={
                "start_date":"2026-11-30","end_date":"2026-12-01",
                "total_accounts":2,"end":90,"end_covered":1,"delta":-10,"covered":1,
                "method":"北京时间有效快照","trend":[{"date":"2026-12-01","value":90,"covered":1}],
                "accounts":[
                    {"platform":"xhs","account_id":"private-id","account_name":"private-name",
                     "latest_date":"2026-12-01","latest":90,"start":100,"end":90,"delta":-10},
                    {"platform":"douyin","account_id":"other-id","account_name":"=2+2",
                     "latest_date":None,"latest":None,"start":None,"end":None,"delta":None}
                ]}
            self.assertTrue(has_report_metrics(report))
            encoded=compact_evidence(report)
            for secret in ("private-id","private-name","other-id","=2+2"):
                self.assertNotIn(secret,encoded)
            evidence=json.loads(encoded)
            self.assertEqual(evidence["followers"]["delta"],-10)
            self.assertIsNone(evidence["followers"]["platforms"][0]["end"])
            self.assertEqual(evidence["followers"]["platforms"][1]["end"],90)
            history=History(root/"reports.db")
            task=history.prepare_manual(report,ModelConfig("",""))
            self.assertIn('"followers"',task["prompt"])
            self.assertNotIn("private-name",task["prompt"])
            record=history.import_manual(json.dumps({"schema":"mediahub.report.v1","request_id":task["request_id"],"markdown":"测试报告"}))
            self.assertEqual(record["evidence"]["followers"],evidence["followers"])
            for rendered in (markdown_bytes(record).decode(),printable_html(record).decode()):
                self.assertIn("粉丝统计",rendered)
                self.assertIn("每日粉丝快照",rendered)
                self.assertIn("-10",rendered)
                self.assertNotIn("private-name",rendered)
            try:
                from openpyxl import load_workbook
                from docx import Document
            except ImportError:
                self.skipTest("optional Office dependencies not installed")
            wb=load_workbook(BytesIO(xlsx_bytes(report)))
            self.assertIn("粉丝统计",wb.sheetnames)
            self.assertIn("粉丝趋势",wb.sheetnames)
            self.assertEqual(wb["粉丝统计"]["H5"].value,-10)
            self.assertEqual(wb["粉丝统计"]["C6"].value,"'=2+2")
            self.assertIsNone(wb["粉丝统计"]["G6"].value)
            doc=Document(BytesIO(docx_bytes(record)))
            self.assertTrue(any("粉丝统计" in p.text for p in doc.paragraphs))
