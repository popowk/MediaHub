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
