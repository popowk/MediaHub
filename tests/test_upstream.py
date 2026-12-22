import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from mediahub.metrics import Store
from mediahub.upstream import sync


class UpstreamTest(unittest.TestCase):
    def test_read_only_sync_and_missing_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "upstream.db"
            destination = Path(tmp) / "metrics.db"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE accountwork (platform TEXT, account_id INTEGER, "
                           "item_id TEXT, fetched_at TEXT, play_count INTEGER, "
                           "like_count INTEGER, comment_count INTEGER, share_count INTEGER, "
                           "collect_count INTEGER, raw_json TEXT)")
                db.execute("INSERT INTO accountwork VALUES "
                           "('douyin', 1, 'v1', '2026-12-01 00:00:00', 100, 0, 5, 0, 0, 'secret')")
            original = source.read_bytes()
            self.assertEqual(sync(source, destination)["processed"], 1)
            self.assertEqual(sync(source, destination)["processed"], 1)
            cache={}
            self.assertEqual(sync(source,destination,cache=cache)["reused"],0)
            self.assertEqual(sync(source,destination,cache=cache)["reused"],1)
            with closing(sqlite3.connect(destination)) as db,db:
                db.execute("DELETE FROM observation")
            self.assertEqual(sync(source,destination,cache=cache)["reused"],0)
            self.assertEqual(source.read_bytes(), original)
            with closing(Store(destination).connect()) as db:
                data = dict(db.execute("SELECT metric, value FROM observation").fetchall())
                self.assertEqual(data["plays"], 100)
                self.assertIsNone(data["likes"])
                self.assertEqual(data["comments"], 5)
            self.assertNotIn(b"secret", destination.read_bytes())
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("INSERT INTO accountwork VALUES ('xhs',2,'x1','2026-12-01 00:00:00',999,4,0,0,0,'secret')")
            sync(source,destination)
            store=Store(destination)
            with closing(store.connect()) as db:
                self.assertIsNone(db.execute("SELECT value FROM observation WHERE platform='xhs' AND metric='plays'").fetchone())
            # Legacy values remain in history but cannot pollute comparative reports.
            store.observe("xhs","2","x1",datetime(2026,12,1,tzinfo=timezone.utc),
                          {"plays":999},"creatorhub_accountwork")
            from mediahub.report import build_report
            report=build_report(store,datetime(2026,11,30,tzinfo=timezone.utc),datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(report["totals"]["plays"]["end"],100)
            for day,reads,exposure in ((1,100,700),(2,140,950)):
                store.observe("xhs","2","x1",datetime(2026,12,day,tzinfo=timezone.utc),
                              {"reads":reads,"impressions":exposure},"xhs_creator_note_manager")
            report=build_report(store,datetime(2026,12,1,tzinfo=timezone.utc),datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(report["totals"]["reads"]["delta"],40)
            self.assertEqual(report["totals"]["impressions"]["delta"],250)
            self.assertEqual(report["rankings"]["reads"]["rows"][0]["value"],40)
            self.assertEqual(report["rankings"]["impressions"]["rows"][0]["value"],250)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("UPDATE accountwork SET fetched_at='2026-12-02 00:00:00', play_count=150")
            sync(source, destination)
            result = Store(destination).interval(
                "douyin", "1", "v1", datetime(2026,12,1,tzinfo=timezone.utc),
                datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(result["metrics"]["plays"]["delta"], 50)


if __name__ == "__main__":
    unittest.main()
