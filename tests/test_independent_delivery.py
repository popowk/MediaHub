"""Independent robot refill while another endpoint is slow."""
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mediahub.dm_queue import DMQueue
from mediahub.notifications import Notifications


class IndependentDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.queue=DMQueue(Path(tmp.name)/"queue.db")
        self.notifications=Notifications()
        self.slow="https://open.feishu.cn/open-apis/bot/v2/hook/slowabcdefgh"
        self.fast="https://open.feishu.cn/open-apis/bot/v2/hook/fastabcdefgh"
        for name,url in (("slow",self.slow),("fast",self.fast),("alias",self.fast)):
            self.notifications.add(name,url,dm_enabled=True)
        self.now=int(time.time())
    def insert(self,name,event,offset=0):
        route=self.notifications.routes()[name]["route_id"]
        with closing(self.queue.connect()) as db,db:
            db.execute("INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time) VALUES(?,?,?,?,?,?)",
                (route,event,name,"douyin","1",self.now+offset))
    def test_new_fast_rows_deliver_while_slow_endpoint_is_in_flight(self):
        self.insert("slow","slow")
        entered=threading.Event()
        release=threading.Event()
        fast_done=threading.Event()
        calls=[]
        results=[]
        def deliver(target,message):
            if target["url"]==self.slow:
                entered.set()
                if not release.wait(8):
                    raise TimeoutError("test release")
            else:
                calls.append(message)
                if len(calls)==2:
                    fast_done.set()
        with patch("mediahub.dm_queue.dm_message",side_effect=lambda source,row:row["event_id"]),patch(
                "mediahub.dm_queue.deliver",side_effect=deliver):
            worker=threading.Thread(target=lambda:results.append(self.queue.drain_live(self.notifications)))
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self.insert("fast","one")
                self.insert("alias","two",1)
                self.assertTrue(fast_done.wait(5))
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
                worker.join(10)
            self.assertFalse(worker.is_alive())
        self.assertEqual(calls,["one","two"])
        self.assertEqual(results,[3])
        self.assertEqual({row["status"] for row in self.queue.list()},{"sent"})

    def test_total_budget_and_shutdown_are_preserved(self):
        for i in range(4):
            self.insert("fast",str(i),i)
        stop=threading.Event()
        with patch("mediahub.dm_queue.deliver") as send:
            self.assertEqual(self.queue.drain_live(self.notifications,limit=2,stop_event=stop),2)
            self.assertEqual(send.call_count,2)
            stop.set()
            self.assertEqual(self.queue.drain_live(self.notifications,stop_event=stop),0)
            self.assertEqual(send.call_count,2)
        self.assertEqual(self.queue.health()["pending"],2)
