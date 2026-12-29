import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock,patch

from mediahub import inbox


class InboxTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source=Path(tmp.name)/"source.db"
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform TEXT,nickname TEXT,alias TEXT,group_name TEXT,status TEXT,account_role TEXT,follower_count INTEGER,aweme_count INTEGER,cookie TEXT);
                INSERT INTO douyinaccount VALUES(1,'douyin','shop','','','active','hybrid',0,0,'secret');
                INSERT INTO douyinaccount VALUES(2,'xhs','other','','','invalid','hybrid',0,0,'secret');
                CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,peer_nickname TEXT,peer_uid TEXT,peer_sec_uid TEXT,last_text TEXT,last_time INTEGER,unread_count INTEGER);
                INSERT INTO dmconversation VALUES(1,'douyin',1,'c:1','customer','uid','sec','latest',35,1);
                INSERT INTO dmconversation VALUES(2,'xhs',2,'c:1','other','uid2','','private other',36,1);
                CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,direction TEXT,text TEXT,msg_type TEXT,create_time INTEGER);
            """)
            db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?,?)",[(i,"douyin",1,"c:1",str(i),"in" if i%2 else "out",str(i),"text",i) for i in range(1,36)])
            db.execute("INSERT INTO dmmessage VALUES(36,'douyin',1,'c:1','last:c:1','in','35','text',35)")
            db.execute("INSERT INTO dmmessage VALUES(37,'xhs',2,'c:1','other','in','private other','text',36)")

    def test_recall_handoff_requires_current_sent_record_and_never_deletes(self):
        wb=SimpleNamespace(source=self.source,upstream_port=8000)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmmessage SET direction='out' WHERE id=36")
        with patch.object(inbox.catalog,"call",return_value={"ok":True}) as call:
            for args in ((1,"c:1",35,35),(2,"c:1",34,34),(1,"c:1",34,35),
                         (1,"wrong",34,34),(1,"c:1",36,35),(True,"c:1",34,34)):
                with self.assertRaises(ValueError):
                    inbox.recall_window(wb,*args)
            call.assert_not_called()
            self.assertEqual(inbox.recall_window(wb,1,"c:1",34,34),{"state":"window_opened"})
            call.assert_called_once_with(8000,"/api/accounts/1/open-browser",{},timeout=40)
            call.return_value={"ok":True,"opened_verification_url":True}
            self.assertEqual(inbox.recall_window(wb,1,"c:1",34,34),{"state":"verification"})
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("SELECT text FROM dmmessage WHERE id=34").fetchone(),("34",))

    def test_hidden_history_filtered_before_paging(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmmessage SET direction='hidden' WHERE id IN (34,35,36)")
            db.execute("UPDATE dmmessage SET direction='system' WHERE id=33")
        result=inbox.messages(self.source,1,"c:1",10)
        self.assertEqual([m["id"] for m in result["messages"]],list(range(24,34)))
        self.assertEqual(result["real_count"],9)

    def test_latest_window_and_account_isolation(self):
        result=inbox.messages(self.source,1,"c:1",10)
        self.assertEqual([m["text"] for m in result["messages"]],[str(i) for i in range(26,36)])
        self.assertTrue(result["has_more"])
        self.assertEqual(result["real_count"],10)
        self.assertEqual(result["summary_count"],0)
        self.assertEqual(len(inbox.messages(self.source,1,"c:1")["messages"]),30)
        self.assertEqual(len(inbox.messages(self.source,1,"c:1",100)["messages"]),35)
        self.assertNotIn("private other",str(result))
        self.assertNotIn("secret",str(inbox.conversations(self.source,1)))
        with self.assertRaises(ValueError):
            inbox.messages(self.source,1,"unknown")
        with self.assertRaises(ValueError):
            inbox.messages(self.source,1,"c:1",1)

    def test_unpatched_douyin_never_submits_a_browser_task(self):
        wb=SimpleNamespace(source=self.source,upstream_status=Mock())
        with patch("mediahub.inbox.catalog.call") as call:
            with self.assertRaisesRegex(ValueError,"适配未就绪"):
                inbox.reply(wb,1,"c:1","hello","a"*32)
            call.assert_not_called()

    def test_reply_uses_selected_recipient_and_original_submission_key(self):
        wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock(),douyin_reply_ready=True)
        with patch("mediahub.inbox.catalog.call",return_value={"ok":True,"id":15,"status":"pending","ran":False,"execution_error":"private"}) as call:
            result=inbox.reply(wb,1,"c:1","hello","a"*32)
            self.assertFalse(result["sent"])
            self.assertEqual(result["status"],"pending")
            self.assertNotIn("private",str(result))
            args=call.call_args
            self.assertEqual(args.args[:2],(12345,"/api/account-actions"))
            self.assertEqual(args.args[2]["target_uid"],"uid")
            self.assertEqual(args.args[2]["conv_id"],"c:1")
            self.assertEqual(args.kwargs["idempotency_key"],"a"*32)
            with self.assertRaises(ValueError):
                inbox.reply(wb,2,"c:1","hello","b"*32)
            self.assertEqual(call.call_count,1)
            call.return_value={"ok":True,"id":15,"status":"done","ran":True}
            self.assertTrue(inbox.reply(wb,1,"c:1","hello","a"*32)["sent"])
        with patch("mediahub.inbox.catalog.call",return_value={"ok":True,"fetched":10}) as call:
            self.assertEqual(inbox.history(wb,1,"c:1")["fetched"],10)
            self.assertEqual(call.call_args.args[1],"/api/accounts/1/dm/conversations/c%3A1/fetch-history")

    def test_reply_status_is_scoped_and_never_contains_message_content(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("""CREATE TABLE accountactiontask(id INTEGER PRIMARY KEY,platform TEXT,
                account_id INTEGER,conv_id TEXT,action TEXT,source_rule_id INTEGER,status TEXT,
                created_at TEXT,done_at TEXT,next_allowed_at TEXT,content TEXT,error TEXT)""")
            db.executemany("INSERT INTO accountactiontask VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",[
                (1,"douyin",1,"c:1","send_dm",None,"pending","2026-12-10",None,None,"private text","private error"),
                (2,"douyin",1,"c:1","send_dm",None,"uncertain","2026-12-10",None,None,"private text","private error"),
                (3,"xhs",2,"c:1","send_dm",None,"done","2026-12-10",None,None,"other",""),
                (4,"douyin",1,"c:1","send_dm",9,"done","2026-12-10",None,None,"auto reply",""),
                (5,"douyin",1,"other","send_dm",None,"done","2026-12-10",None,None,"other",""),
                (6,"douyin",1,"c:1","follow",None,"done","2026-12-10",None,None,"",""),
            ])
        rows=inbox.reply_status(self.source,1,"c:1")
        self.assertEqual([(r["id"],r["status"]) for r in rows],[(2,"uncertain"),(1,"pending")])
        self.assertNotIn("private",str(rows))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountactiontask SET status='done' WHERE id=2")
        self.assertEqual(inbox.reply_status(self.source,1,"c:1")[0]["status"],"done")

    def test_unread_counts_are_scoped_to_platform_and_account(self):
        accounts=inbox.inbox_accounts(self.source)+[
            {"id":3,"platform":"kuaishou","nickname":"unsupported","alias":"","status":"active"}]
        rows=inbox.account_directory(self.source,accounts)
        by_id={r["id"]:r for r in rows}
        self.assertEqual(by_id[1]["unread"],1)
        self.assertEqual(by_id[2]["unread"],1)
        self.assertEqual(by_id[1]["unread_conversations"],1)
        self.assertNotIn(3,by_id)
        self.assertNotIn("secret",str(rows))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmconversation SET unread_count=3 WHERE account_id=1")
        self.assertEqual(inbox.account_directory(self.source,accounts)[0]["unread"],3)

    def test_aggregate_filters_preserve_account_identity(self):
        rows=inbox.aggregate_conversations(self.source)
        self.assertEqual([(r["account_id"],r["conv_id"]) for r in rows],[(2,"c:1"),(1,"c:1")])
        self.assertEqual(rows[1]["account_name"],"shop")
        self.assertEqual([r["account_id"] for r in inbox.aggregate_conversations(self.source,search="latest")],[1])
        self.assertEqual([r["account_id"] for r in inbox.aggregate_conversations(self.source,ident=2)],[2])
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmconversation SET unread_count=0 WHERE account_id=1")
            db.execute("INSERT INTO dmconversation VALUES(3,'xhs',1,'wrong-platform','hidden','','','hidden',99,9)")
        self.assertEqual([r["account_id"] for r in inbox.aggregate_conversations(self.source,unread=True)],[2])
        self.assertNotIn("hidden",str(inbox.aggregate_conversations(self.source)))
        with self.assertRaises(ValueError):
            inbox.aggregate_conversations(self.source,ident=99)

    def test_notice_before_summary_is_visible_scoped_and_readable(self):
        import time
        from mediahub.dm_queue import DMQueue,message_identity
        q=DMQueue(self.source.with_name("queue.db"))
        now=int(time.time())
        wb=SimpleNamespace(source=self.source,dm_queue=q)
        def notify(mid,conv,text,account=1):
            stamp=now+mid-40
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("INSERT INTO dmmessage VALUES(?,'douyin',?,?,?,'in',?,'text',?)",
                           (mid,account,conv,str(mid),text,stamp))
            event=message_identity(dict(platform="douyin",account_id=account,conv_id=conv,msg_id=str(mid)))
            with closing(q.connect()) as db,db:
                for route in ("a","b"):
                    db.execute("""INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time,
                        source_id,queued_at) VALUES(?,?,'','douyin',?,?,?,?)""",(route,event,str(account),stamp,mid,now))
        def listing(**kw):
            return inbox.aggregate_conversations(self.source,queue=q,**kw)
        def count():
            return inbox.account_directory(self.source,inbox.inbox_accounts(self.source),queue=q)[0]["unread"]
        notify(40,"new","测试一")
        notify(41,"new","测试二")
        row=listing(unread=True)[0]
        self.assertEqual((row["awaiting_summary"],row["last_text"],row["unread_count"]),(1,"测试二",2))
        self.assertEqual(count(),3)
        self.assertEqual(len(listing(search="测试二")),1)
        self.assertFalse(listing(ident=2,search="测试二"))
        self.assertFalse(inbox.messages(self.source,1,"new")["can_reply"])
        with patch("mediahub.inbox.catalog.call") as upstream:
            inbox.mark_read(wb,1,"new")
            upstream.assert_not_called()
        self.assertEqual(count(),1)
        self.assertFalse(listing(unread=True,search="测试二"))
        notify(42,"new","测试三")
        self.assertEqual(count(),2)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO dmconversation VALUES(4,'douyin',1,'new','已确认','uid3','','旧摘要',?,0)",(now,))
        self.assertEqual([(r["last_text"],r["unread_count"],r["awaiting_summary"]) for r in listing()
                          if r["conv_id"]=="new"],[("测试三",1,0)])
        self.assertTrue(inbox.messages(self.source,1,"new")["can_reply"])
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO dmmessage VALUES(43,'douyin',1,'new','43','out','已回复','text',?)",(now+3,))
        self.assertEqual(listing()[0]["last_text"],"已回复")
        self.assertEqual(count(),1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmmessage SET direction='hidden' WHERE id IN (40,41)")
            db.execute("UPDATE dmmessage SET msg_id='different' WHERE id=42")
        self.assertEqual(listing(search="已确认")[0]["last_text"],"旧摘要")

    def test_mark_read_is_explicit_and_local(self):
        wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock())
        with patch("mediahub.inbox.catalog.call",return_value={"ok":True}) as call:
            self.assertEqual(inbox.mark_read(wb,1,"c:1"),{"ok":True,"scope":"local"})
            self.assertEqual(call.call_args.args[:2],(12345,"/api/accounts/1/dm/conversations/c%3A1/mark-read"))
            with self.assertRaises(ValueError):
                inbox.mark_read(wb,1,"unknown")
            self.assertEqual(call.call_count,1)

    def test_kuaishou_not_exposed_in_inbox_but_account_and_history_preserved(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO douyinaccount VALUES(3,'kuaishou','ks','','','active','hybrid',0,0,'secret')")
            db.execute("INSERT INTO dmconversation VALUES(3,'kuaishou',3,'c:1','ks customer','uid','','preview',40,5)")
        self.assertEqual(len(inbox.aggregate_conversations(self.source)),2)
        self.assertNotIn(3,[a["id"] for a in inbox.account_directory(self.source,inbox.catalog.accounts(self.source))])
        for action,args in ((inbox.aggregate_conversations,(self.source,3)),(inbox.messages,(self.source,3,"c:1",10)),
                            (inbox.reply_payload,(self.source,3,"c:1","hello"))):
            with self.assertRaises(ValueError):
                action(*args)
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM douyinaccount WHERE id=3").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM dmconversation WHERE account_id=3").fetchone()[0],1)

    def test_summary_does_not_count_as_real_history(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmmessage WHERE account_id=1")
            db.execute("INSERT INTO dmmessage VALUES(1,'douyin',1,'c:1','last:c:1','in','preview','text',35)")
        result=inbox.messages(self.source,1,"c:1",10)
        self.assertEqual(result["real_count"],0)
        self.assertEqual(result["summary_count"],1)
        self.assertEqual(result["messages"][0]["summary_only"],1)

    def test_disappeared_conversation_remains_readable_without_reply_target(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmconversation WHERE account_id=1")
        self.assertEqual([r["account_id"] for r in inbox.aggregate_conversations(self.source)],[2])
        rows=inbox.aggregate_conversations(self.source,archived=True)
        self.assertEqual([(r["account_id"],r["conv_id"],r["archived"]) for r in rows],[(1,"c:1",1)])
        self.assertEqual(rows[0]["last_text"],"35")
        self.assertEqual(len(inbox.aggregate_conversations(self.source,search="shop",archived=True)),1)
        self.assertEqual(inbox.aggregate_conversations(self.source,ident=2,archived=True),[])
        self.assertEqual(inbox.aggregate_conversations(self.source,unread=True,archived=True),[])
        window=inbox.messages(self.source,1,"c:1",10)
        self.assertTrue(window["archived"])
        self.assertEqual(window["real_count"],10)
        self.assertEqual([r["text"] for r in window["messages"]],[str(i) for i in range(26,36)])
        wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock())
        with patch("mediahub.inbox.catalog.call") as call:
            for action in (inbox.history,inbox.mark_read):
                with self.assertRaises(ValueError):
                    action(wb,1,"c:1")
            with self.assertRaises(ValueError):
                inbox.reply(wb,1,"c:1","hello","a"*32)
            call.assert_not_called()
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmmessage WHERE account_id=1 AND msg_id NOT LIKE 'last:%'")
        self.assertEqual(inbox.aggregate_conversations(self.source,archived=True),[])
        with self.assertRaises(ValueError):
            inbox.messages(self.source,1,"c:1")

    def test_video_channel_history_and_scoped_reply(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO douyinaccount VALUES(4,'shipinhao','wx','','','active','hybrid',0,0,'secret')")
            db.execute("INSERT INTO dmconversation VALUES(4,'shipinhao',4,'wx:1','customer','uid','','recent',50,4)")
            db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?,?)",
                [(100+i,"shipinhao",4,"wx:1",str(i),"unknown" if i==3 else "in",str(i),"text",i+40) for i in range(1,13)])
        self.assertEqual(len(inbox.aggregate_conversations(self.source)),3)
        self.assertEqual(len(inbox.aggregate_conversations(self.source,ident=4)),1)
        result=inbox.messages(self.source,4,"wx:1",10)
        self.assertFalse(result["read_only"])
        self.assertTrue(result["can_reply"])
        self.assertEqual(result["real_count"],10)
        self.assertEqual(result["messages"][0]["direction"],"unknown")
        self.assertEqual([m["text"] for m in result["messages"]],[str(i) for i in range(3,13)])
        wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock())
        with patch("mediahub.inbox.catalog.call") as call:
            for action in (inbox.history,inbox.mark_read):
                with self.assertRaises(ValueError):
                    action(wb,4,"wx:1")
            call.assert_not_called()
            call.return_value={"ok":True,"id":42,"status":"done","ran":True}
            self.assertTrue(inbox.reply(wb,4,"wx:1","hello","a"*32)["sent"])
            self.assertEqual(call.call_args.args[2]["target_uid"],"uid")
            self.assertEqual(call.call_args.args[2]["conv_id"],"wx:1")
            self.assertEqual(call.call_args.kwargs["idempotency_key"],"a"*32)
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("UPDATE dmconversation SET peer_uid='' WHERE account_id=4")
            self.assertFalse(inbox.messages(self.source,4,"wx:1",10)["can_reply"])
            with self.assertRaises(ValueError):
                inbox.reply(wb,4,"wx:1","hello","b"*32)
            self.assertEqual(call.call_count,1)

    def test_unavailable_source_does_not_report_zero_unread(self):
        accounts=inbox.inbox_accounts(self.source)
        missing=self.source.with_name("missing.db")
        self.assertTrue(all(a["unread"] is None and a["unread_conversations"] is None
                            for a in inbox.account_directory(missing,accounts)))

    def test_unverified_identifiers_are_not_real_history_or_reply_targets(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmmessage WHERE account_id=1")
            db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?,?)",[
                (1,"douyin",1,"c:1","","in","preview","text",35),
                (2,"douyin",1,"c:1",None,"in","unknown","text",36),
                (3,"douyin",1,"c:1","  ","in","blank","text",37),
                (4,"douyin",1,"c:1","last:c:1","in","preview","text",35),
            ])
            db.execute("UPDATE dmconversation SET peer_uid='',peer_sec_uid='' WHERE account_id=1")
        result=inbox.messages(self.source,1,"c:1",10)
        self.assertEqual(result["real_count"],0)
        self.assertEqual(result["summary_count"],4)
        self.assertFalse(result["can_reply"])
        wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock())
        with patch("mediahub.inbox.catalog.call") as call:
            with self.assertRaises(ValueError):
                inbox.reply(wb,1,"c:1","hello","a"*32)
            call.assert_not_called()
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmconversation WHERE account_id=1")
        self.assertEqual(inbox.aggregate_conversations(self.source,archived=True),[])
        with self.assertRaises(ValueError):
            inbox.messages(self.source,1,"c:1",10)

    def test_customer_nickname_fallback_is_scoped_to_verified_peer(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmconversation SET peer_nickname='' WHERE id=1")
            db.executemany("INSERT INTO dmconversation VALUES(?,?,?,?,?,?,?,?,?,?)",[
                (3,"douyin",1,"older","已知客户","uid","sec","",1,0),
                (4,"douyin",1,"conflict","错误名称","uid","different-sec","",99,0),
                (5,"xhs",2,"other","其他账号","uid","sec","",100,0)])
            db.execute("UPDATE dmmessage SET text='联系 138 0013 8000' WHERE id IN (35,36)")
        with patch("mediahub.contact_details.phone_region",return_value="北京"):
            rows=inbox.aggregate_conversations(self.source,search="已知客户")
            self.assertTrue(any(r["conv_id"]=="c:1" and r["peer_nickname"]=="已知客户" for r in rows))
            result=inbox.messages(self.source,1,"c:1",10)
            self.assertEqual(result["peer_nickname"],"已知客户")
            self.assertEqual(result["messages"][-1]["phones"],[{"number":"13800138000","region":"北京"}])
            self.assertNotIn("错误名称",str(result))

    def test_existing_follow_profile_recovers_unknown_customer(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE dmconversation SET peer_nickname='未知客户' WHERE id=1")
            db.execute("CREATE TABLE followedge(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,uid TEXT,sec_uid TEXT,nickname TEXT)")
            db.executemany("INSERT INTO followedge VALUES(?,?,?,?,?,?)",[
                (1,"douyin",1,"uid","sec","已有粉丝昵称"),
                (2,"douyin",1,"uid","other","错误标识"),
                (3,"douyin",2,"uid","sec","其他账号"),
            ])
        self.assertEqual(inbox.messages(self.source,1,"c:1",10)["peer_nickname"],"已有粉丝昵称")
        rows=inbox.aggregate_conversations(self.source,search="已有粉丝昵称")
        self.assertEqual([r["conv_id"] for r in rows],["c:1"])

    def test_contact_summary_only_contains_unique_verified_inbound_numbers(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmmessage WHERE account_id=1")
            db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?,?)",[
                (1,"douyin",1,"c:1","m1","in","13800138000","text",10),
                (2,"douyin",1,"c:1","m2","in","138-0013-8000","text",11),
                (3,"douyin",1,"c:1","m3","out","13900000000","text",12),
                (4,"douyin",1,"c:1","last:c:1","in","13700000000","text",13),
                (5,"douyin",1,"c:1","m5","unknown","13600000000","text",14),
                (6,"douyin",1,"c:1","m6","in","订单号：13500000000","text",15),
            ])
        with patch("mediahub.contact_details.phone_region",return_value="北京") as lookup:
            result=inbox.messages(self.source,1,"c:1",10)
            self.assertEqual(result["contact_phones"],[{"number":"13800138000","region":"北京"}])
            self.assertEqual(sum(bool(m.get("phones")) for m in result["messages"]),2)
            lookup.assert_called_once()

    def test_lead_filter_searches_verified_inbound_history(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmmessage WHERE account_id=1")
            db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?,?)",[
                (1,"douyin",1,"c:1","m1","in","电话：＋８６　１３８－００１３－８０００","text",1),
                (2,"douyin",1,"c:1","m2","out","13900000000","text",2),
                (3,"douyin",1,"c:1","last:c:1","in","13700000000","text",3),
                (4,"douyin",1,"c:1","m4","in","订单号：13600000000","text",4),
                (5,"douyin",1,"c:1","m5","unknown","13500000000","text",5),
            ])
        for query in ("13800138000","+86 138-0013-8000"):
            rows=inbox.aggregate_conversations(self.source,search=query)
            self.assertEqual([(r["account_id"],r["conv_id"]) for r in rows],[(1,"c:1")])
        self.assertEqual([r["account_id"] for r in inbox.aggregate_conversations(self.source,leads=True)],[1])
        for query in ("13900000000","13700000000","13600000000","13500000000"):
            self.assertEqual(inbox.aggregate_conversations(self.source,search=query),[])
        self.assertEqual(inbox.aggregate_conversations(self.source,ident=2,leads=True),[])
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM dmconversation WHERE account_id=1")
        self.assertEqual(inbox.aggregate_conversations(self.source,leads=True),[])
        self.assertEqual([r["account_id"] for r in inbox.aggregate_conversations(self.source,archived=True,search="13800138000")],[1])

    def test_manual_reply_diagnostics_confirm_done_receipt_and_redact_content(self):
        import json
        wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock(),logger=Mock(),douyin_reply_ready=True)
        with patch("mediahub.inbox.catalog.call",return_value={"ok":True,"id":27,"status":"done","ran":False,
                "method":"browser","execution_error":"private upstream body"}):
            result=inbox.reply(wb,1,"c:1","private reply","a"*32)
        self.assertTrue(result["sent"])
        rows=[json.loads(c.args[1]) for c in wb.logger.info.call_args_list if c.args[0]=="detail %s"]
        self.assertEqual([x["stage"] for x in rows],["dispatch","finished"])
        self.assertEqual((rows[-1]["task"],rows[-1]["account_id"],rows[-1]["task_id"],rows[-1]["state"],rows[-1]["sent"]),
                         ("dm_send",1,27,"done",1))
        self.assertNotIn("private",str(rows))
        self.assertNotIn("a"*32,str(rows))
        wb.logger.reset_mock()
        with patch("mediahub.inbox.catalog.call",side_effect=TimeoutError("private reply")):
            with self.assertRaises(TimeoutError):
                inbox.reply(wb,1,"c:1","private reply","a"*32)
        rows=[json.loads(c.args[1]) for c in wb.logger.info.call_args_list if c.args[0]=="detail %s"]
        self.assertEqual(rows[-1]["state"],"uncertain")
        self.assertRegex(rows[-1]["incident"],r"^[a-f0-9]{12}$")
        self.assertNotIn("private reply",str(rows))


    def test_explicit_contact_history_is_inbound_scoped_and_independent_of_window(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO dmmessage VALUES(?,?,?,?,?,?,?,?,?)",[
                (100,"douyin",1,"c:1","old-phone","in","电话13800138000","text",1),
                (101,"douyin",1,"c:1","new-phone","in","电话13800138000","text",2),
                (102,"douyin",1,"c:1","out-phone","out","13900139000","text",3),
                (103,"douyin",1,"c:1","last:c:1","in","13700137000","text",4),
                (104,"xhs",2,"c:1","other-phone","in","13600136000","text",5),
                (105,"xhs",2,"c:1","emoji","in",'{"emojiKey":"[谢谢]","subType":"greeting","image":"https://example.invalid/13500135000"}',"text",6)])
        self.assertEqual(inbox.messages(self.source,1,"c:1",10)["contact_phones"],[])
        result=inbox.contact_history(self.source,1,"c:1")
        self.assertEqual([(p["number"],p["last_seen"]) for p in result["phones"]],[("13800138000",2)])
        self.assertFalse(result["truncated"])
        self.assertEqual([p["number"] for p in inbox.contact_history(self.source,2,"c:1")["phones"]],["13600136000"])
        self.assertEqual(inbox.aggregate_conversations(self.source,2,search="13500135000"),[])
        with self.assertRaises(ValueError):
            inbox.contact_history(self.source,1,"missing")


class DouyinVisibilityTest(unittest.TestCase):
    def test_scoped_visibility(self):
        from mediahub.douyin_realtime_patch import visibility
        def check(ext,kind=7,content="",uid="123456"):
            return visibility(ext,"0:1:123456:654321",uid,"654321",kind,content)
        self.assertEqual(check({"s:visible":"654321","visible_code":"1"}),"hidden")
        self.assertEqual(check({"s:invisible":"123456,654321"},1),"hidden")
        self.assertEqual(check({"s:visible":"123456"}),"")
        self.assertEqual(check({"s:visible":"654321"},uid="111111"),"")
        self.assertEqual(check({"s:visible":"654321,unknown"}),"")
        self.assertEqual(check({},7,'{"text":"[7]"}'),"")
        self.assertEqual(check({},1),"")
        notice={"a:is_server":"true","s:do_not_increase_unread":"true","s:visible":"123456"}
        self.assertEqual(check(notice,1,'{"tips":"智能客服接待结束 {{1}}"}'),"service_end")
        self.assertEqual(check(notice,1,'{"text":"正常消息"}'),"")
        self.assertEqual(check(notice,1,'{"tips":"智能客服接待结束","push_detail":""}'),"service_end")
        self.assertEqual(check(notice,1,'{"tips":"智能客服接待结束","push_detail":"正文"}'),"")
        self.assertEqual(check({},1,'{"tips":"智能客服接待结束"}'),"")
