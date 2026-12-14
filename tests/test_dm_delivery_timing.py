"""Stage-level DM timing with old database migration and conservative failure handling."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mediahub.dm_queue import DMQueue
from mediahub.notifications import Notifications


class DeliveryTimingTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"queue.db"
        self.queue=DMQueue(self.path)
        self.notifications=Notifications()
        self.notifications.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)

    def insert(self,event="m",status="pending"):
        route=self.notifications.routes()["a"]["route_id"]
        with closing(self.queue.connect()) as db,db:
            db.execute("INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time,queued_at,status) VALUES(?,?,?,?,?,?,?,?)",
                       (route,event,"a","xhs","1",1000,1100,status))

    def test_success_persists_independent_webhook_elapsed_time(self):
        self.insert()
        with patch("mediahub.dm_queue.time.time",return_value=1105),patch(
                "mediahub.dm_queue.time.monotonic",side_effect=[10,10.25]),patch(
                "mediahub.dm_queue.deliver") as send:
            self.assertEqual(self.queue.drain(self.notifications),1)
            send.assert_called_once()
        row=DMQueue(self.path).list()[0]
        self.assertEqual((row["event_time"],row["queued_at"],row["send_started_at"],row["sent_at"],row["send_elapsed_ms"]),
                         (1000,1100,1105,1105,250))
        self.assertEqual(row["status"],"sent")

    def test_ambiguous_timeout_records_duration_without_retry(self):
        self.insert()
        with patch("mediahub.dm_queue.time.time",return_value=1105),patch(
                "mediahub.dm_queue.time.monotonic",side_effect=[10,20]),patch(
                "mediahub.dm_queue.deliver",side_effect=TimeoutError("synthetic")) as send:
            self.assertEqual(self.queue.drain(self.notifications),0)
            self.assertEqual(self.queue.drain(self.notifications),0)
            send.assert_called_once()
        row=self.queue.list()[0]
        self.assertEqual((row["status"],row["send_started_at"],row["sent_at"],row["send_elapsed_ms"]),
                         ("uncertain",1105,None,10000))

    def test_local_preparation_failure_has_no_webhook_duration(self):
        self.insert()
        with patch("mediahub.dm_queue.time.time",return_value=1105),patch(
                "mediahub.dm_queue.dm_message",side_effect=sqlite3.OperationalError("locked")),patch(
                "mediahub.dm_queue.deliver") as send:
            self.assertEqual(self.queue.drain(self.notifications),0)
            send.assert_not_called()
        row=self.queue.list()[0]
        self.assertEqual((row["status"],row["send_started_at"],row["send_elapsed_ms"]),("pending",None,None))

    def test_legacy_rows_remain_readable_without_invented_timings(self):
        self.insert(status="sent")
        with closing(self.queue.connect()) as db,db:
            db.execute("UPDATE dm_delivery SET sent_at=1200")
            db.execute("ALTER TABLE dm_delivery DROP COLUMN send_started_at")
            db.execute("ALTER TABLE dm_delivery DROP COLUMN send_elapsed_ms")
        row=DMQueue(self.path).list()[0]
        self.assertEqual((row["queued_at"],row["sent_at"],row["send_started_at"],row["send_elapsed_ms"]),
                         (1100,1200,None,None))

    def test_next_delivery_wait_uses_future_deadline_not_ready_rows(self):
        self.insert("ready")
        self.insert("merged")
        with closing(self.queue.connect()) as db,db:
            db.execute("UPDATE dm_delivery SET due_at=1102 WHERE event_id='merged'")
        with patch("mediahub.dm_queue.time.time",return_value=1100.75):
            self.assertEqual(self.queue.next_delivery_wait(),1.25)
        with patch("mediahub.dm_queue.time.time",return_value=1101.9):
            self.assertEqual(self.queue.next_delivery_wait(),0.25)
        with patch("mediahub.dm_queue.time.time",return_value=1102):
            self.assertEqual(self.queue.next_delivery_wait(),5)
        with patch("mediahub.dm_queue.time.time",return_value=1000):
            self.assertEqual(self.queue.next_delivery_wait(),5)
