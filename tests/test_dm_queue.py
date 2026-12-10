import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from mediahub.dm_queue import DMQueue
from mediahub.notifications import Notifications


class QueueTest(unittest.TestCase):
    def test_route_baseline_dedup_and_redacted_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/"source.db"
            queue = DMQueue(Path(tmp)/"queue.db")
            n = Notifications()
            now = int(time.time())
            with patch("mediahub.notifications.time.time", return_value=now-10):
                n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",
                      dm_enabled=True,platform="douyin",account="1")
                n.add("b","https://open.feishu.cn/open-apis/bot/v2/hook/ijklmnop",
                      dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.executescript("CREATE TABLE douyinaccount (id INTEGER PRIMARY KEY,platform TEXT,alias TEXT,nickname TEXT); INSERT INTO douyinaccount VALUES(1,'douyin','运营账号 A','原昵称');")
                db.execute("CREATE TABLE dmmessage (id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES (?,?,?,?,?,?,?,?)",[
                    (1,"douyin",1,"conv","old",now-20,"in","old"),
                    (2,"douyin",1,"conv","new",now-5,"in","private body"),
                    (3,"douyin",1,"conv","new",now-5,"in","duplicate"),
                    (4,"douyin",1,"conv","out",now-5,"out","outbound"),
                    (5,"xhs",2,"conv","new",now-5,"in","other"),
                ])
            self.assertEqual(queue.scan(source,n),3)
            self.assertEqual(queue.scan(source,n),0)
            with patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n,source=source),3)
                self.assertEqual(queue.drain(n,source=source),0)
                messages=[call.args[1] for call in deliver.call_args_list]
                self.assertEqual(sum("private body" in m for m in messages),2)
                self.assertEqual(sum("账号：运营账号 A" in m for m in messages),2)
                self.assertTrue(all("时间（北京时间）" in m and "账号 ID：" not in m for m in messages))
                self.assertFalse(any("duplicate" in m or "outbound" in m for m in messages))
                self.assertNotIn("private body",str(queue.list()))
                with closing(queue.connect()) as db:
                    self.assertNotIn("private body",str([tuple(row) for row in db.execute("SELECT * FROM dm_delivery")]))
            self.assertEqual({r["status"] for r in queue.list()},{"sent"})

    def test_uncertain_send_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DMQueue(Path(tmp)/"queue.db")
            n = Notifications()
            n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            route = n.routes()["a"]["route_id"]
            with closing(queue.connect()) as db,db:
                db.execute("INSERT INTO dm_delivery (route_id,event_id,target,platform,account,event_time) VALUES (?,?,?,?,?,?)",
                           (route,"event","a","douyin","1",int(time.time())))
            with patch("mediahub.dm_queue.deliver",side_effect=TimeoutError("private")) as d:
                queue.drain(n)
                queue.drain(n)
                self.assertEqual(d.call_count,1)
            self.assertEqual(queue.list()[0]["status"],"uncertain")

    def test_recent_rewritten_rows_are_reconciled_and_real_ids_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (20,"douyin",1,"c","last:c",now-20,"in","summary"),
                    (30,"douyin",1,"c","real-1",now-20,"in","original"),
                ])
            self.assertEqual(queue.scan(source,n),1)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("DELETE FROM dmmessage")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"douyin",1,"c","real-1",now-20,"in","original"),
                    (2,"douyin",1,"c","real-2",now-10,"in","new message"),
                    (3,"douyin",1,"c","last:c",now-10,"in","new message"),
                    (4,"douyin",1,"c","real-3",now-10,"out","sent reply"),
                    (5,"douyin",1,"other","other-msg",now-20,"out","do not expose"),
                ])
            self.assertEqual(queue.scan(source,n),1)
            self.assertEqual(queue.scan(source,n),0)
            with patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n,source=source),2)
                messages=[c.args[1] for c in deliver.call_args_list]
                self.assertEqual(sum("original" in m for m in messages),1)
                self.assertEqual(sum("new message" in m for m in messages),1)
                self.assertFalse(any("do not expose" in m or "sent reply" in m for m in messages))

    def test_video_channel_notifications_include_all_platform_routes_and_real_incoming_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
                n.add("channels","https://open.feishu.cn/open-apis/bot/v2/hook/ijklmnop",
                      dm_enabled=True,platform="shipinhao",account="1")
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"shipinhao",1,"c","m1",now-20,"in","你好"),
                    (2,"shipinhao",1,"c","m1",now-20,"in","duplicate"),
                    (3,"shipinhao",1,"c","last:c",now-20,"in","summary"),
                    (4,"shipinhao",1,"c","m2",now-20,"out","outbound"),
                    (5,"shipinhao",1,"c","m3",now-20,"unknown","unknown"),
                    (6,"shipinhao",2,"c","m4",now-20,"in","other account"),
                    (7,"shipinhao",1,"c","m5",now-120,"in","old"),
                ])
            self.assertEqual(queue.scan(source,n),3)
            self.assertEqual(queue.scan(source,n),0)
            with patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n,source=source),3)
                bodies=[call.args[1] for call in deliver.call_args_list]
                self.assertEqual(sum("你好" in body for body in bodies),2)
                self.assertEqual(sum("other account" in body for body in bodies),1)
                self.assertFalse(any("summary" in body or "outbound" in body or "unknown" in body or "duplicate" in body for body in bodies))
                self.assertEqual(sorted(row["target"] for row in queue.list()),["all","all","channels"])
                self.assertEqual(queue.drain(n,source=source),0)
