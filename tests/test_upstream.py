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
            self.assertEqual(source.read_bytes(), original)
            with closing(Store(destination).connect()) as db:
                data = dict(db.execute("SELECT metric, value FROM observation").fetchall())
                self.assertEqual(data["plays"], 100)
                self.assertIsNone(data["likes"])
                self.assertEqual(data["comments"], 5)
            self.assertNotIn(b"secret", destination.read_bytes())
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("UPDATE accountwork SET fetched_at='2026-12-02 00:00:00', play_count=150")
            sync(source, destination)
            result = Store(destination).interval(
                "douyin", "1", "v1", datetime(2026,12,1,tzinfo=timezone.utc),
                datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(result["metrics"]["plays"]["delta"], 50)


if __name__ == "__main__":
    unittest.main()
