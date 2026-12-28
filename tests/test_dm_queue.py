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
    def test_douyin_blue_v_rating_prompt_does_not_join_real_dm_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            messages=[
                (1,"douyin",1,"c","rating1",now-12,"in","诚邀您评价本次服务（匿名）"),
                (2,"douyin",1,"c","rating2",now-11,"in","　诚邀您评价本次服务(匿名)\n"),
                (3,"douyin",1,"c","real1",now-10,"in","我想评价本次服务"),
                (4,"douyin",1,"c","real2",now-9,"in","为什么收到‘诚邀您评价本次服务（匿名）’？"),
                (5,"xhs",2,"c","other",now-8,"in","诚邀您评价本次服务（匿名）"),
                (6,"douyin",1,"c","sender-only",now-7,"hidden",""),
                (7,"douyin",1,"c","service",now-6,"system","智能客服接待结束"),
            ]
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",messages)
            with patch("mediahub.dm_queue.time.time",return_value=now):
                self.assertEqual(queue.scan(source,n,merge_window=10),3)
                self.assertEqual(queue.scan(source,n,merge_window=10),0)
            with patch("mediahub.dm_queue.time.time",return_value=now+12),patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain_live(n,source=source),3)
            payloads=[call.args[1] for call in deliver.call_args_list]
            self.assertEqual(len(payloads),2)
            douyin=next(p for p in payloads if "平台：抖音" in p)
            self.assertIn("合并消息：2 条",douyin)
            self.assertIn("时间（北京时间）：",douyin)
            self.assertTrue(all("本地入队时间" not in m and "本次发送时间" not in m for m in payloads))
            self.assertIn(messages[2][-1],douyin)
            self.assertIn(messages[3][-1],douyin)
            self.assertNotIn(messages[1][-1].strip(),douyin)
            self.assertTrue(any("平台：小红书" in p and messages[4][-1] in p for p in payloads))
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual(db.execute("SELECT * FROM dmmessage ORDER BY id").fetchall(),messages)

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

    def test_direct_message_before_first_snapshot_resolves_only_this_accounts_peer(self):
        from mediahub.dm_queue import douyin_customer
        from mediahub.douyin_realtime_patch import direct_peer,matching_profile
        conv="0:1:123456:654321"
        self.assertEqual(direct_peer(conv,"123456"),"654321")
        self.assertEqual(direct_peer(conv,"999"),"")
        self.assertEqual(direct_peer(conv+":333","123456"),"")
        row=dict(peer_uid="654321",conv_id=conv,raw_json='{"self_uid":"123456"}',peer_nickname="新客户")
        self.assertEqual(matching_profile([row],conv,"123456","654321"),row)
        for rows in ([row,row],[dict(row,raw_json='{"self_uid":"999"}')],[dict(row,peer_uid="999")]):
            self.assertIsNone(matching_profile(rows,conv,"123456","654321"))
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE douyinaccount(id INTEGER,uid TEXT,platform TEXT,status TEXT);
                INSERT INTO douyinaccount VALUES(1,'123456','douyin','active');
                CREATE TABLE dmconversation(platform TEXT,account_id INTEGER,conv_id TEXT,
                    peer_uid TEXT,peer_sec_uid TEXT,peer_nickname TEXT);
                CREATE TABLE followedge(platform TEXT,account_id INTEGER,uid TEXT,sec_uid TEXT,nickname TEXT);
                INSERT INTO followedge VALUES('douyin',2,'654321','','别的账号');
            """)
            item=dict(account_id=1,conv_id=conv)
            self.assertIn("尾号 4321",douyin_customer(db,item))
            db.execute("INSERT INTO followedge VALUES('douyin',1,'654321','','联系人')")
            self.assertEqual(douyin_customer(db,item),"联系人")

    def test_live_merged_notice_uses_customer_resolved_after_enqueue(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            source=Path(tmp)/"source.db"
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("test","https://oapi.dingtalk.com/robot/send?access_token=abcdefghi",dm_enabled=True,provider="dingtalk")
            conv="0:1:123456:650558"
            with closing(sqlite3.connect(source)) as db,db:
                db.executescript("""
                    CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT);
                    CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,peer_uid TEXT,peer_sec_uid TEXT,peer_nickname TEXT);
                    CREATE TABLE douyinaccount(id INTEGER,uid TEXT,platform TEXT,status TEXT);
                    INSERT INTO douyinaccount VALUES(1,'123456','douyin','active');
                """)
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"douyin",1,conv,"m1",now-2,"in","第一条"),
                    (2,"douyin",1,conv,"m2",now-1,"in","第二条")])
            with patch("mediahub.dm_queue.time.time",return_value=now):
                self.assertEqual(queue.scan(source,n,merge_window=10),2)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("INSERT INTO dmconversation VALUES(1,'douyin',1,?,'650558','MS4wfixture','客户乙')",(conv,))
            with patch("mediahub.dm_queue.time.time",return_value=now+12),patch("mediahub.dm_queue.deliver") as send:
                with self.assertLogs("mediahub.workbench",level="INFO") as logs:
                    self.assertEqual(queue.drain_live(n,source=source),2)
                trace=" ".join(logs.output)
                self.assertEqual(trace.count('"nickname_status":"conversation"'),1)
                for private in ("0558","客户乙","第一条","第二条","MS4wfixture"):
                    self.assertNotIn(private,trace)
                send.assert_called_once()
                body=send.call_args.args[1]
                self.assertIn("客户：客户乙\n",body)
                self.assertIn("合并消息：2 条",body)
                self.assertIn("时间（北京时间）",body)
                for forbidden in ("0558","昵称待同步","本地入队时间","本次发送时间"):
                    self.assertNotIn(forbidden,body)

    def test_merged_douyin_heading_uses_only_verified_names_available_during_render(self):
        import json
        from mediahub import dm_queue
        from mediahub.notifications import beijing_time
        now=int(time.time())
        conv="0:1:123456:650558"
        pending="抖音用户（尾号 0558，昵称待同步）"
        cases=(("matched","客户乙","conversation"),("wrong_peer",pending,"conflict"),
               ("wrong_account",pending,"pending"),("changed_name",pending,"conflict"),
               ("missing_first","客户乙","conversation"),("secure_conflict",pending,"conflict"),
               ("stored_pending","客户乙","conversation"))
        for mode,expected,status in cases:
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                source=Path(tmp)/"source.db"
                queue=DMQueue(Path(tmp)/"queue.db")
                n=Notifications()
                with patch("mediahub.notifications.time.time",return_value=now-60):
                    n.add("test","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
                with closing(sqlite3.connect(source)) as db,db:
                    db.executescript("""
                        CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,
                            conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT);
                        CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,
                            conv_id TEXT,peer_uid TEXT,peer_sec_uid TEXT,peer_nickname TEXT);
                        CREATE TABLE douyinaccount(id INTEGER,uid TEXT,platform TEXT,status TEXT);
                        INSERT INTO douyinaccount VALUES(1,'123456','douyin','active');
                    """)
                    db.executemany("INSERT INTO dmmessage VALUES(?,'douyin',1,?,?,?,'in',?)",
                                   [(1,conv,"m1",now-2,"第一条"),(2,conv,"m2",now-1,"第二条")])
                    if mode in ("changed_name","secure_conflict","stored_pending"):
                        before={"changed_name":"旧名字","secure_conflict":"","stored_pending":pending}[mode]
                        db.execute("INSERT INTO dmconversation VALUES(1,'douyin',1,?,'650558','MS4wFirst',?)",(conv,before))
                read=dm_queue._notice_member
                def read_then_commit(path,row):
                    member=read(path,row)
                    if row["source_id"]==1:
                        self.assertEqual(member.lookup,{"changed_name":"conversation","missing_first":"unverified"}.get(mode,"pending"))
                        with closing(sqlite3.connect(path)) as db,db:
                            if mode in ("changed_name","secure_conflict","stored_pending"):
                                sec="MS4wSecond" if mode=="secure_conflict" else "MS4wFirst"
                                db.execute("UPDATE dmconversation SET peer_nickname='客户乙',peer_sec_uid=? WHERE id=1",(sec,))
                            else:
                                account=2 if mode=="wrong_account" else 1
                                peer="770558" if mode=="wrong_peer" else "650558"
                                db.execute("INSERT INTO dmconversation VALUES(1,'douyin',?,?,?,'','客户乙')",
                                           (account,conv,peer))
                    return member
                with self.assertLogs("mediahub.workbench",level="INFO") as logs:
                    with patch("mediahub.dm_queue.time.time",return_value=now):
                        self.assertEqual(queue.scan(source,n,merge_window=10),2)
                    if mode=="missing_first":
                        with closing(sqlite3.connect(source)) as db,db:
                            db.execute("DELETE FROM dmmessage WHERE id=1")
                    with patch("mediahub.dm_queue.time.time",return_value=now+9),patch("mediahub.dm_queue.deliver") as send:
                        self.assertEqual(queue.drain_live(n,source=source),0)
                        send.assert_not_called()
                    with patch("mediahub.dm_queue.time.time",return_value=now+10),patch(
                            "mediahub.dm_queue._notice_member",side_effect=read_then_commit),patch("mediahub.dm_queue.deliver") as send:
                        self.assertEqual(queue.drain_live(n,source=source),2)
                        self.assertEqual(queue.drain_live(n,source=source),0)
                        send.assert_called_once()
                        body=send.call_args.args[1]
                self.assertIn("客户："+expected+"\n",body)
                self.assertIn("时间（北京时间）："+beijing_time(now-2),body)
                self.assertIn(beijing_time(now-1)[11:]+"  第二条",body)
                self.assertIn("合并消息：2 条",body)
                self.assertNotIn("本次发送时间",body)
                self.assertNotIn("本地入队时间",body)
                details=[json.loads(line.split("detail ",1)[1]) for line in logs.output if "detail " in line]
                queued=next(d for d in details if "nickname_enqueued_ms" in d)
                rendered=next(d for d in details if "nickname_rendered_ms" in d)
                self.assertEqual(rendered["nickname_status"],status)
                self.assertLessEqual(queued["nickname_enqueued_ms"],rendered["nickname_rendered_ms"])
                expected_refs=[dm_queue.message_identity(dict(platform="douyin",account_id=1,conv_id=conv,msg_id=mid))[:16]
                               for mid in ("m1","m2")]
                self.assertEqual(queued["nickname_members"],[dict(trace=key,queued_at=now) for key in expected_refs])
                self.assertEqual(queued["nickname_members"],rendered["nickname_members"])
                for private in (conv,'"650558"','"770558"',"MS4wFirst","MS4wSecond","客户乙","旧名字","第一条","第二条"):
                    self.assertNotIn(private," ".join(logs.output))

    def test_douyin_partial_contact_never_bridges_conflicting_secure_ids(self):
        import json
        now=int(time.time())
        peer,conv="650558","0:1:123456:650558"
        pending="抖音用户（尾号 0558，昵称待同步）"
        # Exact row, additional account conversations, account follows, expected heading and status.
        cases=(
            (("","SecureCurrent","未核实名称"),(),((peer,"SecureOther","旧名字"),),pending,"conflict"),
            ((peer,"",""),((peer,"SecureCurrent",""),(peer,"","旧名字")),
             ((peer,"SecureOther",""),),pending,"conflict"),
            (("","SecureCurrent","未核实名称"),(),(),pending,"pending"),
            (("","SecureCurrent","未核实名称"),(),((peer,"SecureCurrent","正确客户"),),"正确客户","linked"),
            ((peer,"SecureCurrent",""),(),((peer,"SecureCurrent","正确客户"),),"正确客户","linked"),
        )
        for case,(current,history,follows,expected,status) in enumerate(cases):
            for count in (1,2):
                with self.subTest(case=case,count=count),tempfile.TemporaryDirectory() as tmp:
                    source=Path(tmp)/"source.db"
                    queue=DMQueue(Path(tmp)/"queue.db")
                    notices=Notifications()
                    with patch("mediahub.notifications.time.time",return_value=now-60):
                        notices.add("test","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
                    with closing(sqlite3.connect(source)) as db,db:
                        db.executescript("""
                            CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,
                                conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT);
                            CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,
                                conv_id TEXT,peer_uid TEXT,peer_sec_uid TEXT,peer_nickname TEXT);
                            CREATE TABLE followedge(platform TEXT,account_id INTEGER,uid TEXT,sec_uid TEXT,nickname TEXT);
                            CREATE TABLE douyinaccount(id INTEGER,uid TEXT,platform TEXT,status TEXT);
                            INSERT INTO douyinaccount VALUES(1,'123456','douyin','active');
                            INSERT INTO followedge VALUES('douyin',2,'650558','SecureOther','其他账号');
                        """)
                        db.execute("INSERT INTO dmconversation VALUES(1,'douyin',1,?,?,?,?)",(conv,*current))
                        db.executemany("INSERT INTO dmconversation VALUES(?,'douyin',1,?,?,?,?)",
                                       [(i+2,"history"+str(i),*row) for i,row in enumerate(history)])
                        db.executemany("INSERT INTO followedge VALUES('douyin',1,?,?,?)",follows)
                        db.executemany("INSERT INTO dmmessage VALUES(?,'douyin',1,?,?,?,'in','合成正文')",
                                       [(i,conv,"m"+str(i),now-3+i) for i in range(1,count+1)])
                    with patch("mediahub.dm_queue.time.time",return_value=now):
                        self.assertEqual(queue.scan(source,notices,merge_window=10),count)
                    with patch("mediahub.dm_queue.time.time",return_value=now+10),patch(
                            "mediahub.dm_queue.deliver") as send,self.assertLogs("mediahub.workbench",level="INFO") as logs:
                        self.assertEqual(queue.drain_live(notices,source=source),count)
                        self.assertEqual(queue.drain_live(notices,source=source),0)
                    send.assert_called_once()
                    body=send.call_args.args[1]
                    self.assertIn("客户："+expected+"\n",body)
                    self.assertEqual("合并消息：" in body,count==2)
                    for private in ("旧名字","其他账号","未核实名称","SecureCurrent","SecureOther"):
                        self.assertNotIn(private,body)
                    renders=[json.loads(line.split("detail ",1)[1]) for line in logs.output if "nickname_rendered_ms" in line]
                    self.assertEqual([r["nickname_status"] for r in renders],[status])

    def test_webhook_customer_nickname_is_scoped_and_not_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.execute("CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,peer_nickname TEXT)")
                db.executemany("INSERT INTO dmconversation VALUES(?,?,?,?,?)",[
                    (1,"douyin",1,"shared","客户甲"),
                    (2,"shipinhao",1,"shared","客户乙"),
                    (3,"shipinhao",2,"shared","客户丙"),
                    (4,"xhs",2,"blank","   "),
                    (5,"douyin",9,"missing","不相关客户"),
                ])
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"douyin",1,"shared","m1",now-20,"in","抖音正文"),
                    (2,"shipinhao",1,"shared","m2",now-19,"in","视频号正文"),
                    (3,"shipinhao",2,"shared","m3",now-18,"in",""),
                    (4,"xhs",2,"blank","m4",now-17,"in","小红书正文"),
                    (5,"douyin",1,"missing","m5",now-16,"in","缺失会话正文"),
                    (6,"douyin",1,"shared","m6",now-15,"out","自己回复"),
                ])
            self.assertEqual(queue.scan(source,n),5)
            self.assertEqual(queue.scan(source,n),0)
            with patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n,source=source),5)
                bodies=[call.args[1] for call in deliver.call_args_list]
                for nickname,body in (("客户甲","抖音正文"),("客户乙","视频号正文"),
                                      ("客户丙","非文本消息"),("未知客户","小红书正文"),
                                      ("未知客户","缺失会话正文")):
                    self.assertTrue(any("客户："+nickname+"\n" in m and body in m for m in bodies),bodies)
                self.assertFalse(any("不相关客户" in m or "自己回复" in m for m in bodies))
                self.assertEqual(queue.drain(n,source=source),0)
            with closing(queue.connect()) as db:
                records=str([tuple(row) for row in db.execute("SELECT * FROM dm_delivery")])
                for value in ("客户甲","客户乙","客户丙","视频号正文"):
                    self.assertNotIn(value,records)

    def test_shared_scan_preserves_each_route_activation_and_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            for name,enabled_at in (("old",now-60),("new",now-20)):
                with patch("mediahub.notifications.time.time",return_value=enabled_at):
                    n.add(name,"https://open.feishu.cn/open-apis/bot/v2/hook/"+name+"abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"xhs",1,"c","a",now-40,"in","older"),
                    (2,"xhs",1,"c","b",now-10,"in","newer"),
                ])
            original=sqlite3.connect
            queries=[]
            def traced(path,*args,**kwargs):
                db=original(path,*args,**kwargs)
                if "source.db" in str(path):
                    db.set_trace_callback(queries.append)
                return db
            with patch("mediahub.dm_queue.sqlite3.connect",side_effect=traced):
                self.assertEqual(queue.scan(source,n),3)
            self.assertEqual(sum("FROM dmmessage WHERE id>" in q for q in queries),1)
            self.assertEqual(sum("FROM dmmessage" in q and "WHERE create_time>" in q for q in queries),1)
            self.assertEqual(sorted(r["target"] for r in queue.list()),["new","old","old"])
            self.assertEqual(queue.scan(source,n),0)


    def test_reconciliation_and_idle_drain_do_not_write_unchanged_queue(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                for name in ("a","b"):
                    n.add(name,"https://open.feishu.cn/open-apis/bot/v2/hook/"+name+"abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,'xhs',1,'c',?,?,'in','body')",
                               ((i,str(i),now-10) for i in range(1,503)))
            from mediahub.dm_queue import message_identity
            with patch("mediahub.dm_queue.message_identity",wraps=message_identity) as identity:
                self.assertEqual(queue.scan(source,n),1004)
                self.assertEqual(identity.call_count,502)
            queries=[]
            original=queue.connect
            def traced():
                db=original()
                db.set_trace_callback(queries.append)
                return db
            with patch.object(queue,"connect",side_effect=traced):
                self.assertEqual(queue.scan(source,n),0)
            self.assertFalse(any(q.lstrip().upper().startswith(("INSERT","UPDATE","DELETE","BEGIN")) for q in queries))
            with closing(queue.connect()) as db,db:
                db.execute("UPDATE dm_delivery SET status='sent'")
            # Simulate an available credential vault and an obsolete route.
            routes=n.routes()
            notifications=Mock(secure_storage=True)
            notifications.routes.return_value=routes
            queries.clear()
            with patch.object(queue,"connect",side_effect=traced):
                self.assertEqual(queue.drain(notifications),0)
                self.assertFalse(any(q.lstrip().upper().startswith(("UPDATE","BEGIN")) for q in queries))
                with closing(queue.connect()) as db,db:
                    db.execute("INSERT INTO dm_delivery (route_id,event_id,target,platform,account,event_time) VALUES ('obsolete','event','old','xhs','1',?)",(now,))
                self.assertEqual(queue.drain(notifications),0)
            with closing(queue.connect()) as db:
                self.assertEqual(db.execute("SELECT status FROM dm_delivery WHERE route_id='obsolete'").fetchone()[0],"cancelled")
            notifications.route_target.assert_not_called()

    def test_local_preparation_failure_is_retryable_without_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            route=n.routes()["a"]["route_id"]
            now=int(time.time())
            with closing(queue.connect()) as db,db:
                db.execute("INSERT INTO dm_delivery (route_id,event_id,target,platform,account,event_time) VALUES (?,?,?,?,?,?)",
                           (route,"event","a","douyin","1",now))
            with patch("mediahub.dm_queue.time.time",return_value=now),patch(
                "mediahub.dm_queue.dm_message",side_effect=OSError("private path")),patch("mediahub.dm_queue.deliver") as send:
                self.assertEqual(queue.drain(n),0)
                send.assert_not_called()
                row=queue.list()[0]
                self.assertEqual((row["status"],row["attempts"]),("pending",1))
                self.assertNotIn("private path",str(row))
                self.assertEqual(queue.drain(n),0)
                self.assertEqual(queue.list()[0]["attempts"],1)
            with patch("mediahub.dm_queue.time.time",return_value=now+61),patch("mediahub.dm_queue.deliver") as send:
                self.assertEqual(queue.drain(n),1)
                self.assertEqual(queue.drain(n),0)
                send.assert_called_once()
            self.assertEqual(queue.list()[0]["status"],"sent")


    def test_phone_region_and_recovered_name_in_webhook(self):
        from mediahub.dm_queue import dm_message,message_identity
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            now=int(time.time())
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.execute("INSERT INTO dmmessage VALUES(1,'xhs',1,'c','m',?,'in','电话13800138000')",(now,))
                db.execute("CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,peer_nickname TEXT,peer_uid TEXT,peer_sec_uid TEXT,last_time INTEGER)")
                db.executemany("INSERT INTO dmconversation VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"xhs",1,"c","","u","",now),
                    (2,"xhs",1,"older","已知客户","u","",now-10),
                    (3,"xhs",2,"c","其他客户","u","",now)])
            queued={"platform":"xhs","account":"1","event_time":now,"source_id":1,
                    "event_id":message_identity({"platform":"xhs","account_id":1,"conv_id":"c","msg_id":"m"})}
            with patch("mediahub.dm_queue.account_display",return_value="账号"),patch("mediahub.contact_details.phone_region",return_value="北京"):
                message=dm_message(source,queued)
            self.assertIn("客户：已知客户",message)
            self.assertIn("13800138000 · 北京",message)
            self.assertNotIn("其他客户",message)


    def test_xhs_summary_and_unverified_direction_do_not_trigger_webhook(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"xhs",1,"c","last:c",now-10,"in","summary"),
                    (2,"xhs",1,"c"," ",now-10,"in","blank id"),
                    (3,"xhs",1,"c","m1",now-10,"unknown","unknown sender"),
                    (4,"xhs",1,"c","m2",now-10,"in","real inbound")])
            self.assertEqual(queue.scan(source,n),1)
            with patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n,source=source),1)
                self.assertIn("real inbound",deliver.call_args.args[1])
                self.assertNotIn("summary",deliver.call_args.args[1])


    def test_unchanged_scan_skips_sql_but_detects_wal_and_forces_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.execute("INSERT INTO dmmessage VALUES(1,'xhs',1,'c','m1',?,'in','message')",(now-20,))
                db.commit()
                self.assertEqual(queue.scan(source,n,skip_unchanged=True),1)
                with patch.object(queue,"connect",wraps=queue.connect) as connect:
                    self.assertEqual(queue.scan(source,n,skip_unchanged=True),0)
                    connect.assert_not_called()
                    db.execute("UPDATE dmmessage SET msg_id='m2' WHERE id=1")
                    db.commit()
                    self.assertEqual(queue.scan(source,n,skip_unchanged=True),1)
                    self.assertEqual(connect.call_count,1)
                    queue._last_scan_at-=31
                    self.assertEqual(queue.scan(source,n,skip_unchanged=True),0)
                    self.assertEqual(connect.call_count,2)

    def test_unchanged_scan_still_drains_full_cursor_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,'xhs',1,'c',?,?,'in','old')",((i,str(i),now-120) for i in range(1,2002)))
            self.assertEqual(queue.scan(source,n,skip_unchanged=True),0)
            self.assertIsNone(queue._last_scan_signature)
            self.assertEqual(queue.scan(source,n,skip_unchanged=True),0)
            self.assertIsNotNone(queue._last_scan_signature)
            with closing(queue.connect()) as db:
                self.assertEqual(db.execute("SELECT last_id FROM dm_cursor").fetchone()[0],2001)

    def test_local_notification_worker_observes_both_platforms_without_browser(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from mediahub.web import Workbench
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.commit()
                wb=SimpleNamespace(source=source,dm_queue=queue,notifications=n,
                    stop_event=Mock(),notify_scan_wake=Mock(),notify_wake=Mock(),logger=Mock())
                wb.stop_event.is_set.side_effect=[False,False,False,True]
                wb.stop_event.wait.return_value=False
                rounds=[]
                def wait(timeout):
                    self.assertEqual(timeout,0.75)
                    rounds.append(len(rounds)+1)
                    if len(rounds)==1:
                        db.execute("INSERT INTO dmmessage VALUES(1,'douyin',1,'c','d1',?,'in','douyin message')",(now-10,))
                    elif len(rounds)==2:
                        db.execute("INSERT INTO dmmessage VALUES(2,'xhs',1,'c','x1',?,'in','xhs message')",(now-9,))
                    db.commit()
                wb.notify_scan_wake.wait.side_effect=wait
                Workbench.notification_scan_loop(wb)
                self.assertEqual(rounds,[1,2,3])
                self.assertEqual(wb.notify_scan_wake.clear.call_count,3)
                self.assertEqual(wb.notify_wake.set.call_count,2)
                self.assertEqual([c.args for c in wb.stop_event.wait.call_args_list],[(0.25,)]*3)
                self.assertEqual(queue.scan(source,n,skip_unchanged=True),0)
                with patch("mediahub.dm_queue.deliver") as deliver,patch("mediahub.dm_queue.time.time",return_value=now+15):
                    self.assertEqual(queue.drain(n,source=source),2)
                    self.assertEqual(queue.drain(n,source=source),0)
                    bodies=[c.args[1] for c in deliver.call_args_list]
                    self.assertTrue(any("douyin message" in b for b in bodies))
                    self.assertTrue(any("xhs message" in b for b in bodies))

    def test_notification_timing_separates_discovery_from_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            with patch("mediahub.notifications.time.time",return_value=1000):
                n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.execute("INSERT INTO dmmessage VALUES(1,'douyin',1,'c','m1',1120,'in','hello')")
            with patch("mediahub.dm_queue.time.time",return_value=2000):
                self.assertEqual(queue.scan(source,n),1)
            first=queue.list()[0]
            self.assertEqual((first["event_time"],first["queued_at"],first["sent_at"]),(1120,2000,None))
            with patch("mediahub.dm_queue.time.time",return_value=2005),patch("mediahub.dm_queue.deliver") as send:
                self.assertEqual(queue.drain(n,source=source),1)
                self.assertNotIn("本地入队时间",send.call_args.args[1])
                self.assertNotIn("本次发送时间",send.call_args.args[1])
                self.assertIn("时间（北京时间）：",send.call_args.args[1])
            last=queue.list()[0]
            self.assertEqual((last["queued_at"],last["sent_at"]),(2000,2005))
            self.assertEqual(DMQueue(queue.path).list()[0]["sent_at"],2005)

    def test_distinct_robots_deliver_without_waiting_for_slow_robot(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            slow="https://open.feishu.cn/open-apis/bot/v2/hook/slowabcdefgh"
            fast="https://oapi.dingtalk.com/robot/send?access_token=fastabcdefgh"
            n.add("slow",slow,dm_enabled=True)
            n.add("fast",fast,dm_enabled=True,provider="dingtalk")
            now=int(time.time())
            routes=n.routes()
            with closing(queue.connect()) as db,db:
                db.executemany("INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time) VALUES(?,?,?,?,?,?)",
                    [(routes[name]["route_id"],name,name,"douyin","1",now) for name in routes])
            entered=threading.Event()
            fast_sent=threading.Event()
            release=threading.Event()
            results=[]
            def send(target,message):
                if target["url"]==slow:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("test release timeout")
                else:
                    fast_sent.set()
            with patch("mediahub.dm_queue.deliver",side_effect=send):
                worker=threading.Thread(target=lambda:results.append(queue.drain(n)))
                worker.start()
                try:
                    self.assertTrue(entered.wait(3))
                    self.assertTrue(fast_sent.wait(3))
                finally:
                    release.set()
                    worker.join(6)
                self.assertFalse(worker.is_alive())
                self.assertEqual(results,[2])
                self.assertEqual(queue.drain(n),0)
            self.assertEqual({row["status"] for row in queue.list()},{"sent"})

    def test_same_robot_aliases_remain_serial_and_oldest_first(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            url="https://open.feishu.cn/open-apis/bot/v2/hook/sharedabcdefgh"
            n.add("a",url,dm_enabled=True)
            n.add("b",url,dm_enabled=True)
            routes=n.routes()
            now=int(time.time())
            with closing(queue.connect()) as db,db:
                db.executemany("INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time) VALUES(?,?,?,?,?,?)",
                    [(routes[name]["route_id"],name,name,"xhs","1",now+offset)
                     for name,offset in (("a",0),("b",1))])
            calls=[]
            def send(target,message):
                calls.append((threading.get_ident(),message))
            with patch("mediahub.dm_queue.dm_message",side_effect=lambda source,row:row["event_id"]),patch(
                    "mediahub.dm_queue.deliver",side_effect=send):
                self.assertEqual(queue.drain(n),2)
            self.assertEqual(calls,[(threading.get_ident(),"a"),(threading.get_ident(),"b")])

    def test_shared_endpoint_cooldown_cannot_consume_other_robot_batch_slots(self):
        from mediahub import webhook_gate
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            url="https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh"
            n.add("a",url,dm_enabled=True)
            n.add("alias",url,dm_enabled=True)
            n.add("b","https://open.feishu.cn/open-apis/bot/v2/hook/ijklmnop",dm_enabled=True)
            routes=n.routes()
            with closing(queue.connect()) as db,db:
                for name in ("a","alias","b"):
                    db.execute("INSERT INTO dm_delivery (route_id,event_id,target,platform,account,event_time) VALUES (?,?,?,?,?,?)",
                               (routes[name]["route_id"],name,name,"douyin","1",now-(10 if name=="b" else 30)))
            with webhook_gate.reserve(queue.path,routes["a"]) as allowed:
                self.assertTrue(allowed)
                self.assertEqual(set(queue._ready_batches(n,1)),{routes["b"]["url"]})
                with closing(queue.connect()) as db,db:
                    webhook_gate.defer(db,routes["a"],now+60)
            self.assertEqual(set(queue._ready_batches(n,1)),{routes["b"]["url"]})
            with patch("mediahub.dm_queue.time.time",return_value=now+61):
                self.assertEqual(set(queue._ready_batches(n,3)),{url,routes["b"]["url"]})
            self.assertTrue(all(row["attempts"]==0 for row in queue.list()))

    def test_fair_batch_leaves_room_for_newer_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            for name in ("backlog","new"):
                n.add(name,"https://open.feishu.cn/open-apis/bot/v2/hook/"+name+"abcdefgh",dm_enabled=True)
            routes=n.routes()
            now=int(time.time())
            with closing(queue.connect()) as db,db:
                db.executemany("INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time) VALUES(?,?,?,?,?,?)",
                    [(routes["backlog"]["route_id"],str(i),"backlog","douyin","1",now-100+i) for i in range(12)]
                    +[(routes["new"]["route_id"],"new","new","xhs","2",now)])
            with patch("mediahub.dm_queue.deliver"):
                self.assertEqual(queue.drain(n,limit=2),2)
            sent=[row["target"] for row in queue.list() if row["status"]=="sent"]
            self.assertEqual(sorted(sent),["backlog","new"])

    def test_both_entrypoints_share_complete_notification_worker_lifecycle(self):
        import ast
        from types import SimpleNamespace
        from unittest.mock import Mock
        from mediahub.web import Workbench
        wb=SimpleNamespace(account_sync=SimpleNamespace(progress_wake=Mock()),
            worker=Mock(),inbox_worker=Mock(),xhs_auto_worker=Mock(),report_worker=Mock(),
            notify_scan_worker=Mock(),notify_worker=Mock(),comment_notify_worker=Mock(),interaction_notify_worker=Mock(),stop_event=Mock(),
            notify_wake=Mock(),notify_scan_wake=Mock(),comment_notify_wake=Mock(),interaction_notify_wake=Mock(),inbox_realtime=Mock())
        Workbench.start_workers(wb)
        Workbench.stop_workers(wb)
        Workbench.join_workers(wb)
        for worker in (wb.worker,wb.inbox_worker,wb.xhs_auto_worker,wb.report_worker,wb.notify_scan_worker,wb.notify_worker,wb.comment_notify_worker,wb.interaction_notify_worker):
            worker.start.assert_called_once_with()
            worker.join.assert_called_once_with(timeout=3)
        for event in (wb.stop_event,wb.account_sync.progress_wake,wb.notify_wake,wb.notify_scan_wake,wb.comment_notify_wake,wb.interaction_notify_wake):
            event.set.assert_called_once_with()
        wb.inbox_realtime.shutdown.assert_called_once_with()
        root=Path(__file__).resolve().parents[1]
        for relative in ("bootstrap.py","mediahub/web.py"):
            tree=ast.parse((root/relative).read_text(encoding="utf-8"))
            main=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=="main")
            calls=[node.func.attr for node in ast.walk(main) if isinstance(node,ast.Call)
                   and isinstance(node.func,ast.Attribute) and isinstance(node.func.value,ast.Name)
                   and node.func.value.id=="workbench"]
            for method in ("start_workers","stop_workers","join_workers"):
                self.assertEqual(calls.count(method),1,(relative,method))

    def test_health_counts_all_pending_not_only_recent_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            now=2000
            with closing(queue.connect()) as db,db:
                db.executemany("INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time,status,due_at,queued_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    [("r",str(i),"a","douyin","1",now-1000,"pending",0,now-900) for i in range(130)]
                    +[("r","retry","a","xhs","1",now-60,"pending",now+60,now-55),
                      ("r","sending","a","xhs","1",now-20,"sending",0,now-10),
                      ("r","done","a","xhs","1",now-10,"sent",0,now-5)])
            self.assertEqual(len(queue.list()),100)
            with patch("mediahub.dm_queue.time.time",return_value=now):
                self.assertEqual(queue.health(),{"pending":131,"sending":1,"ready":130,
                    "retry_waiting":1,"oldest_ready_seconds":900,"next_retry":2060})

    def test_temporary_source_read_failure_retries_before_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            queue=DMQueue(Path(tmp)/"queue.db")
            n=Notifications()
            now=int(time.time())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.execute("INSERT INTO dmmessage VALUES(1,'xhs',1,'c','m',?,'in','real body')",(now-10,))
            self.assertEqual(queue.scan(source,n),1)
            connect=sqlite3.connect
            def temporarily_locked(path,*args,**kwargs):
                if "source.db" in str(path):
                    raise sqlite3.OperationalError("database is locked")
                return connect(path,*args,**kwargs)
            with patch("mediahub.dm_queue.account_display",return_value="账号"),patch(
                    "mediahub.dm_queue.sqlite3.connect",side_effect=temporarily_locked),patch(
                    "mediahub.dm_queue.deliver") as send,patch("mediahub.dm_queue.time.time",return_value=now):
                self.assertEqual(queue.drain(n,source=source),0)
                send.assert_not_called()
                self.assertEqual(queue.list()[0]["status"],"pending")
            with patch("mediahub.dm_queue.time.time",return_value=now+61),patch(
                    "mediahub.dm_queue.deliver") as send:
                self.assertEqual(queue.drain(n,source=source),1)
                self.assertIn("real body",send.call_args.args[1])
                send.assert_called_once()

    def test_inbox_scheduler_is_independent_of_general_maintenance(self):
        import ast
        import threading
        from types import SimpleNamespace
        from unittest.mock import Mock
        from mediahub.web import Workbench
        wb=SimpleNamespace(inbox_sync=Mock(),inbox_realtime=Mock(),comment_inbox=Mock(),
            interaction_probe=Mock(),stop_event=Mock(),logger=Mock())
        wb.stop_event.is_set.side_effect=[False,True]
        wb.inbox_sync.tick.side_effect=RuntimeError("synthetic scheduler failure")
        with patch("mediahub.web.log_error") as logged:
            Workbench.inbox_loop(wb)
        wb.inbox_realtime.tick.assert_called_once_with(wb)
        wb.inbox_sync.tick.assert_called_once_with(wb)
        wb.comment_inbox.tick.assert_called_once_with(wb)
        wb.interaction_probe.tick.assert_called_once_with(wb.logger)
        wb.stop_event.wait.assert_called_once_with(5)
        logged.assert_called_once()
        # Structural regression: the maintenance loop no longer owns either
        # inbox tick, and the common launch helper includes the new worker.
        root=Path(__file__).resolve().parents[1]
        tree=ast.parse((root/"mediahub/web.py").read_text(encoding="utf-8"))
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="Workbench")
        loop=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="loop")
        self.assertFalse(any(isinstance(n,ast.Attribute) and n.attr in ("inbox_sync","inbox_realtime") for n in ast.walk(loop)))
        # Real thread: a blocked maintenance task must not prevent inbox ticks.
        release=threading.Event()
        busy=threading.Event()
        received=threading.Event()
        def maintenance():
            busy.set()
            release.wait(3)
        wb.stop_event=threading.Event()
        wb.inbox_sync.tick.side_effect=None
        wb.inbox_realtime.tick.side_effect=lambda _:received.set()
        other=threading.Thread(target=maintenance)
        worker=threading.Thread(target=Workbench.inbox_loop,args=(wb,))
        other.start()
        try:
            self.assertTrue(busy.wait(2))
            worker.start()
            self.assertTrue(received.wait(2))
            self.assertTrue(other.is_alive())
        finally:
            wb.stop_event.set()
            release.set()
            other.join(4)
            if worker.ident is not None:
                worker.join(4)
        self.assertFalse(worker.is_alive())

    def test_rewritten_message_beyond_first_200(self):
        from mediahub.dm_queue import dm_message, message_identity
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            now=int(time.time())
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",
                    [(i,"douyin",1,"other",str(i),now,"in","unrelated body")
                     for i in range(1,251)]+[
                    (251,"douyin",2,"c","m",now,"in","wrong account"),
                    (252,"xhs",1,"c","m",now,"in","wrong platform"),
                    (253,"douyin",1,"c","m",now,"out","wrong direction"),
                    (254,"douyin",1,"c","m",now,"in","correct rewritten body")])
            queued={"platform":"douyin","account":"1","source_id":1,"event_time":now,
                    "event_id":message_identity(dict(platform="douyin",account_id=1,conv_id="c",msg_id="m"))}
            result=dm_message(source,queued)
            self.assertIn("correct rewritten body",result)
            for value in ("unrelated body","wrong account","wrong platform","wrong direction"):
                self.assertNotIn(value,result)
            queued["source_id"]=None
            self.assertIn("correct rewritten body",dm_message(source,queued))

    def test_verified_primary_key_avoids_scoped_fallback(self):
        from mediahub.dm_queue import source_candidates, message_identity
        with closing(sqlite3.connect(":memory:")) as db,db:
            db.row_factory=sqlite3.Row
            db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
            db.execute("INSERT INTO dmmessage VALUES(1,'xhs',2,'c','m',123,'in','known')")
            statements=[]
            db.set_trace_callback(statements.append)
            queued={"platform":"xhs","account":"2","source_id":1,"event_time":123}
            with closing(source_candidates(db,queued)) as rows:
                row=next(rows)
                self.assertEqual(row["text"],"known")
                self.assertEqual(message_identity(row),message_identity(dict(platform="xhs",account_id=2,conv_id="c",msg_id="m")))
            self.assertEqual(len(statements),1)
            self.assertIn("WHERE id=1",statements[0])

    def test_verified_duplicate_recovers_empty_original_body_only(self):
        from mediahub.dm_queue import dm_message, message_identity
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?)",[
                    (1,"xhs",1,"c","m",123,"in",""),
                    (2,"xhs",2,"c","m",123,"in","wrong account"),
                    (3,"xhs",1,"other","m",123,"in","wrong thread"),
                    (4,"xhs",1,"c","m",123,"out","wrong direction"),
                    (5,"xhs",1,"c","m",123,"in","recovered body"),
                    (6,"xhs",1,"c","m",123,"in","later duplicate")])
            queued={"platform":"xhs","account":"1","source_id":1,"event_time":123,
                    "event_id":message_identity(dict(platform="xhs",account_id=1,conv_id="c",msg_id="m"))}
            result=dm_message(source,queued)
            self.assertIn("recovered body",result)
            self.assertNotIn("wrong",result)
            self.assertNotIn("later duplicate",result)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("UPDATE dmmessage SET text='original body' WHERE id=1")
            result=dm_message(source,queued)
            self.assertIn("original body",result)
            self.assertNotIn("recovered body",result)


    def test_http_429_pauses_all_aliases_for_same_robot_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"queue.db"
            queue=DMQueue(path)
            n=Notifications()
            url="https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh"
            n.add("a",url,dm_enabled=True)
            n.add("b",url,dm_enabled=True)
            n.add("other","https://open.feishu.cn/open-apis/bot/v2/hook/ijklmnop",dm_enabled=True)
            routes=n.routes()
            now=int(time.time())
            with closing(queue.connect()) as db,db:
                db.executemany("INSERT INTO dm_delivery (route_id,event_id,target,platform,account,event_time) VALUES (?,?,?,?,?,?)",
                    [(routes[name]["route_id"],name,name,"douyin","1",now-5) for name in routes])
            def send(target,message):
                if target["url"]==url:
                    raise HTTPError(url,429,"rate limited",{"Retry-After":"120"},None)
            with patch("mediahub.dm_queue.time.time",return_value=now),patch("mediahub.dm_queue.deliver",side_effect=send) as deliver:
                self.assertEqual(queue.drain(n),1)
                self.assertEqual(deliver.call_count,2)
                self.assertEqual(queue.drain(n),0)
                self.assertEqual(queue.health()["retry_waiting"],2)
            queue=DMQueue(path)
            with patch("mediahub.dm_queue.time.time",return_value=now+119),patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n),0)
                deliver.assert_not_called()
            with patch("mediahub.dm_queue.time.time",return_value=now+120),patch("mediahub.dm_queue.deliver") as deliver:
                self.assertEqual(queue.drain(n),2)
                self.assertEqual(deliver.call_count,2)
                self.assertEqual(queue.drain(n),0)
            self.assertTrue(all(row["status"]=="sent" for row in queue.list()))
