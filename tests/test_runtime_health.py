import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from mediahub import runtime_health


class RuntimeHealthTest(unittest.TestCase):
    def test_local_sample_reports_workers_queue_and_database_sizes_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"private-notifications.sqlite"
            now=int(time.time())
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("CREATE TABLE dm_delivery(status TEXT,due_at INTEGER,queued_at INTEGER,content TEXT)")
                db.executemany("INSERT INTO dm_delivery VALUES(?,?,?,?)",[
                    ("pending",now-10,now-30,"private message"),
                    ("pending",now+1000,now-20,"private message"),
                    ("sending",now,now-40,"private message"),
                    ("sent",now,now-100,"private message")])
            workers={name:Mock(is_alive=Mock(return_value=True)) for name in runtime_health.WORKERS}
            workers["inbox_worker"].is_alive.return_value=False
            wb=SimpleNamespace(destination=Path(tmp)/"metrics.db",dm_queue=SimpleNamespace(path=path),
                               logger=Mock(),**workers)
            result=runtime_health.sample(wb,time.monotonic()-600)
            self.assertGreaterEqual(result["uptime_seconds"],600)
            self.assertFalse(result["workers"]["inbox_worker"])
            self.assertEqual(result["dm_queue"]["pending"],2)
            self.assertEqual(result["dm_queue"]["ready"],1)
            self.assertEqual(result["dm_queue"]["retry_waiting"],1)
            self.assertEqual(result["dm_queue"]["sending"],1)
            self.assertGreaterEqual(result["dm_queue"]["oldest_ready_seconds"],30)
            self.assertGreater(result["database_bytes"]["notifications_db"],0)
            self.assertEqual(result["database_bytes"]["metrics_db"],0)
            runtime_health.log_sample(wb,time.monotonic())
            line=wb.logger.info.call_args.args[1]
            self.assertNotIn(tmp,line)
            self.assertNotIn("private",line)
            self.assertIn("health",json.loads(line))
            wb.dm_queue.path=Path(tmp)/"missing.db"
            self.assertEqual(runtime_health.sample(wb,time.monotonic())["dm_queue"],{"state":"unavailable"})
            self.assertFalse(wb.dm_queue.path.exists())
