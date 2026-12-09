from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from mediahub.metrics import Store
from mediahub.report import build_report, export_csv, build_comparison, comparison_window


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

    def test_matched_period_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Store(Path(tmp)/"m.db")
            for n,v in [(1,10),(2,20),(3,40)]:
                s.observe("douyin","private","matched",day(n),{"plays":v},"source")
            for n,v in [(1,100),(2,110),(3,105)]:
                s.observe("douyin","private","decrease",day(n),{"plays":v},"source")
            for n,v in [(2,10),(3,1000)]:
                s.observe("xhs","new","new",day(n),{"plays":v},"source")
            for n,v in [(1,5),(2,5),(3,10)]:
                s.observe("xhs","old","zero",day(n),{"likes":v},"source")
            r=build_comparison(s,day(2),day(3),mode="previous")
            self.assertEqual(r["comparison"]["totals"]["plays"]["matched"],1)
            self.assertEqual(r["comparison"]["totals"]["plays"]["current"],20)
            self.assertEqual(r["comparison"]["totals"]["plays"]["previous"],10)
            self.assertEqual(r["comparison"]["totals"]["plays"]["percent"],100.0)
            self.assertIsNone(r["comparison"]["totals"]["likes"]["percent"])
            self.assertEqual(len(r["platforms"]),2)
            self.assertIn("周期比较",export_csv(r).decode("utf-8-sig"))
            self.assertNotIn("comparison",build_comparison(s,day(2),day(3)))

    def test_year_comparison_leap_day(self):
        a=datetime(2024,2,29,tzinfo=timezone.utc)
        b=datetime(2024,3,1,tzinfo=timezone.utc)
        x,y=comparison_window(a,b,"year")
        self.assertEqual(x,datetime(2023,2,28,tzinfo=timezone.utc))
        self.assertEqual(y,datetime(2023,3,1,tzinfo=timezone.utc))
