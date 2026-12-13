"""History list uses a backwards index scan and preserves every delivery."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mediahub.dm_queue import DMQueue


class DeliveryHistoryIndexTests(unittest.TestCase):
    def test_migrate_old_descending_index_and_preserve_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"queue.sqlite"
            queue=DMQueue(path)
            with closing(queue.connect()) as db,db:
                db.execute("DROP INDEX dm_event_fifo")
                db.execute("CREATE INDEX dm_event_time ON dm_delivery(event_time DESC)")
                db.executemany("""INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time,status)
                    VALUES('route',?,?,'douyin','1',?,'sent')""",[(str(i),str(i),i//50) for i in range(4000)])
                expected=[r[0] for r in db.execute("SELECT target FROM dm_delivery ORDER BY event_time DESC,rowid DESC LIMIT 100")]
            queue=DMQueue(path)
            self.assertEqual([r["target"] for r in queue.list()],expected)
            with closing(queue.connect()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM dm_delivery").fetchone()[0],4000)
                indexes={r[1] for r in db.execute("PRAGMA index_list(dm_delivery)")}
                self.assertIn("dm_event_fifo",indexes)
                self.assertNotIn("dm_event_time",indexes)
                plan=" ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN SELECT target FROM dm_delivery ORDER BY event_time DESC,rowid DESC LIMIT 100"))
                self.assertIn("dm_event_fifo",plan)
                self.assertNotIn("TEMP B-TREE",plan)
            self.assertEqual(DMQueue(path).list(),queue.list())
