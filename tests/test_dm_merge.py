"""Ten-second local notification aggregation with persistent per-message identities."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from mediahub.dm_queue import DMQueue
from mediahub.notifications import Notifications


class MessageBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source=Path(self.tmp.name)/"source.db"
        self.path=Path(self.tmp.name)/"queue.db"
        self.queue=DMQueue(self.path)
        self.notifications=Notifications()
        with patch("mediahub.notifications.time.time",return_value=1000):
            self.notifications.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
            db.execute("CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,peer_nickname TEXT)")
            db.execute("INSERT INTO dmconversation VALUES(1,'xhs',1,'c','客户甲')")

    def insert(self,i,stamp,body,platform="xhs",account=1,conv="c"):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,'in',?)",(i,platform,account,conv,str(i),stamp,body))

    def scan(self,now):
        with patch("mediahub.dm_queue.time.time",return_value=now):
            return self.queue.scan(self.source,self.notifications,merge_window=10)

    def drain(self,now):
        with patch("mediahub.dm_queue.time.time",return_value=now):
            return self.queue.drain_live(self.notifications,source=self.source)

    def test_fixed_window_and_independent_customers(self):
        self.insert(1,1100,"你好")
        self.assertEqual(self.scan(1100),1)
        self.insert(2,1106,"多少钱")
        self.insert(3,1106,"另外客户",conv="other")
        self.insert(4,1106,"另外账号",account=2)
        self.insert(5,1106,"另外平台",platform="douyin")
        self.assertEqual(self.scan(1106),4)
        self.queue=DMQueue(self.path)
        with patch("mediahub.dm_queue.deliver") as send:
            self.assertEqual(self.drain(1109),0)
            self.assertEqual(self.drain(1110),2)
            self.assertEqual(send.call_count,1)
            self.assertIn("合并消息：2 条",send.call_args.args[1])
            self.assertIn("你好",send.call_args.args[1])
            self.assertIn("多少钱",send.call_args.args[1])
            self.assertNotIn("另外客户",send.call_args.args[1])
            self.assertEqual(self.drain(1116),3)
            self.assertEqual(send.call_count,4)
            self.assertEqual(self.scan(1117),0)
            self.assertEqual(self.drain(1120),0)
        self.assertEqual(len(self.queue.list()),5)
        self.assertTrue(all(r["status"]=="sent" for r in self.queue.list()))

    def test_group_not_extended_forever_and_delayed_history_separated(self):
        self.insert(1,1100,"first")
        self.insert(2,1120,"distant")
        self.scan(1120)
        self.insert(3,1129,"near second")
        self.scan(1129)
        self.insert(4,1130,"next window")
        self.scan(1130)
        with patch("mediahub.dm_queue.deliver") as send:
            self.assertEqual(self.drain(1130),3)
            self.assertEqual(send.call_count,2)
            self.assertEqual(self.drain(1140),1)
            self.assertEqual(send.call_count,3)

    def test_uncertain_group_never_replayed(self):
        self.insert(1,1100,"one")
        self.insert(2,1101,"two")
        self.scan(1101)
        with patch("mediahub.dm_queue.deliver",side_effect=TimeoutError) as send:
            self.assertEqual(self.drain(1111),0)
            self.assertEqual(send.call_count,1)
        self.queue=DMQueue(self.path)
        with patch("mediahub.dm_queue.deliver") as send:
            self.assertEqual(self.drain(1500),0)
            send.assert_not_called()
        self.assertEqual({r["status"] for r in self.queue.list()},{"uncertain"})
