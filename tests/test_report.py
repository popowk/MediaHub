from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from mediahub.metrics import Store
from mediahub.report import build_report, export_csv


def day(n):
    return datetime(2026, 12, n, tzinfo=timezone.utc)


class ReportTest(unittest.TestCase):
    def test_coverage_filter_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "m.db")
            for item, account, n, plays, likes in [
                ("=unsafe", "a", 1, 10, 5), ("=unsafe", "a", 2, 50, 3),
                ("v2", "b", 2, 99, None), ("v3", "c", 3, 100, 100),
            ]:
                store.observe("douyin", account, item, day(n),
                              {"plays": plays, "likes": likes}, "official")
            store.observe("xhs", "a", "v4", day(1), {"reads": 5}, "official")
            store.observe("xhs", "a", "v4", day(2), {"reads": 9}, "official")
            r = build_report(store, day(1), day(2))
            self.assertEqual(r["work_count"], 3)
            self.assertEqual(r["account_count"], 3)
            self.assertEqual(r["totals"]["plays"]["delta"], 40)
            self.assertEqual(r["totals"]["plays"]["covered"], 1)
            self.assertEqual(r["totals"]["reads"]["delta"], 4)
            self.assertEqual(r["totals"]["likes"]["delta"], -2)
            self.assertIsNone(r["totals"]["shares"]["delta"])
            filtered = build_report(store, day(1), day(2), "douyin", "a")
            self.assertEqual(filtered["work_count"], 1)
            csv = export_csv(filtered).decode("utf-8-sig")
            self.assertIn("'=unsafe", csv)
            self.assertIn("decreased", csv)

    def test_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = build_report(Store(Path(tmp) / "m.db"), day(1), day(2))
            self.assertEqual(r["work_count"], 0)
            self.assertIsNone(r["totals"]["plays"]["delta"])
