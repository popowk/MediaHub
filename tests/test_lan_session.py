import json
import sqlite3
import time
import threading
from contextlib import closing
from unittest.mock import patch
from mediahub.interaction_probe import douyin_events, save_observation
from test_interaction_douyin_entry import seed
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request
from mediahub.access import Access
from mediahub.network import verifier
from mediahub.lan_session import Sessions
from mediahub.web import Workbench,create_server
from test_unified_gateway import FixtureHandler,running,OPENER
from http.server import ThreadingHTTPServer

class TestLan(Access):
    @property
    def lan(self):
        return True

class LanUpstream(FixtureHandler):
    def do_GET(self):
        if self.path=="/api/dm/stream?account_id=4&hold=1":
            self.send_response(200)
            self.send_header("Content-Type","text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: ready\n\n")
            self.wfile.flush()
            if self.server.send_next.wait(5):
                self.wfile.write(b"data: private\n\n")
            return
        if self.path=="/api/settings/engine":
            return self.output({"values":{"xhs_dm_monitor_enabled":True,"xhs_dm_realtime_enabled":True}})
        super().do_GET()


def seed_messages(wb):
    now=int(time.time())
    seed(wb.source,now)
    with closing(sqlite3.connect(wb.source)) as db,db:
        db.executescript("""
            CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,
                peer_nickname TEXT,peer_uid TEXT,peer_sec_uid TEXT,last_text TEXT,last_time INTEGER,unread_count INTEGER);
            INSERT INTO dmconversation VALUES(1,'douyin',1,'c:1','测试访客','uid','sec','局域网私信',35,1);
            CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,
                msg_id TEXT,direction TEXT,text TEXT,msg_type TEXT,create_time INTEGER);
            INSERT INTO dmmessage VALUES(1,'douyin',1,'c:1','m','in','局域网私信','text',35);
        """)
    wb.comment_inbox.configure(True)
    wb.interaction_probe.configure(True)
    notices=[{"nid":101,"nid_str":"101","type":5,"create_time":now,
              "comment":{"comment":{"text":"测试互动","user":{"nickname":"测试访客"}}}},
             {"nid":102,"nid_str":"102","type":400,"aweme_id":"77","create_time":now}]
    save_observation(wb.interaction_probe.path,"douyin",1,"notifications",200,"notice_list_v2",2,
                     douyin_events(notices))


class SessionTest(unittest.TestCase):
    def test_cookie_lifetime_and_limits(self):
        access=TestLan(username="operator",password_verifier=verifier("1"),session_login=True)
        session=Sessions(access)
        for _ in range(5):
            self.assertEqual(session.login("192.168.1.2","bad")[1],401)
        self.assertEqual(session.login("192.168.1.2","1")[1],429)
        token,status=session.login("192.168.1.3","1")
        self.assertEqual(status,200)
        self.assertTrue(session.valid(session.header(token)))
        self.assertNotIn(token,session.tokens)
        session.logout(session.header(token))
        self.assertFalse(session.valid(session.header(token)))

    def test_http_login_native_and_logout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            upstream=ThreadingHTTPServer(("127.0.0.1",0),LanUpstream)
            upstream.received=[]
            with running(upstream):
                wb=Workbench(root/"upstream.db",root/"data"/"metrics.sqlite",upstream.server_address[1])
                seed_messages(wb)
                access=TestLan(username="operator",password_verifier=verifier("1"),
                               session_login=True,native_lan=True)
                try:
                    with running(create_server(wb,0,access)) as base:
                        def post(path,payload,headers=None):
                            return OPENER.open(Request(base+path,method="POST",data=json.dumps(payload).encode(),
                               headers={"Origin":base,"Content-Type":"application/json",**(headers or {})}),timeout=5)
                        with OPENER.open(base+"/",timeout=5) as response:
                            html=response.read()
                            self.assertIn(b'id="login"',html)
                            self.assertNotIn(b'id="username"',html)
                        routes=("/api/status","/creatorhub/","/creatorhub/api/settings","/api/network",
                                "/api/comment-inbox","/api/interaction-inbox","/api/inbox/accounts",
                                "/api/inbox/messages?account=1&conv=c:1","/creatorhub/api/dm/stream?account_id=4")
                        for route in routes:
                            with self.assertRaises(HTTPError) as e:
                                OPENER.open(base+route,timeout=5)
                            self.assertEqual(e.exception.code,401)
                            self.assertIsNone(e.exception.headers.get("WWW-Authenticate"))
                        payload={"password":"1"}
                        with self.assertRaises(HTTPError) as e:
                            post("/api/session/login",payload,{"Origin":"http://evil.example"})
                        self.assertEqual(e.exception.code,403)
                        with post("/api/session/login",payload) as response:
                            header=response.headers["Set-Cookie"]
                            self.assertIn("HttpOnly",header)
                            self.assertIn("SameSite=Strict",header)
                            cookie=header.split(";",1)[0]
                        headers={"Cookie":cookie}
                        def get(path):
                            with OPENER.open(Request(base+path,headers=headers),timeout=5) as r:
                                return json.load(r)
                        for route in routes+("/api/inbox/aggregate","/api/inbox-sync","/api/inbox-realtime",
                                "/api/inbox-xhs-realtime","/api/comment-inbox/summary","/api/interaction-inbox/delivery",
                                "/api/comment-inbox/delivery","/api/http-diagnostics","/api/logs?mode=detail"):
                            with self.subTest(route=route),OPENER.open(Request(base+route,headers=headers),timeout=5) as response:
                                self.assertEqual(response.status,200)
                        self.assertTrue(get("/api/status")["network_configurable"])
                        self.assertTrue(get("/api/maintenance")["can_delete_backups"])
                        self.assertIn("summary",get("/api/logs?summary=1"))
                        self.assertIn("客户留言",str(get("/api/comment-inbox?platform=douyin")))
                        self.assertIn("不同平台",str(get("/api/comment-inbox?platform=xhs")))
                        self.assertEqual(get("/api/interaction-inbox")["rows"][0]["event_id"],"101")
                        self.assertEqual(get("/api/inbox/messages?account=1&conv=c:1")["messages"][0]["text"],"局域网私信")
                        for route,payload in (
                            ("/api/comment-inbox/mark",{"work_id":1,"comment_id":"a","handled":True}),
                            ("/api/interaction-inbox/mark",{"event_id":"101","platform":"douyin","account_id":1,"handled":True}),
                            ("/api/interaction-inbox/configure",{"enabled":True}),
                        ):
                            with self.subTest(route=route),post(route,payload,headers) as r:
                                self.assertEqual(r.status,200)
                        self.assertIn("客户留言",str(get("/api/comment-inbox?status=handled")))
                        self.assertEqual(get("/api/interaction-inbox?state=handled")["total"],1)
                        reply={"account_id":1,"conv_id":"c:1","text":"答复","key":"a"*32}
                        with patch("mediahub.inbox.reply",return_value={"ok":True}) as send:
                            for invalid,code in (({},401),({**headers,"Origin":"https://evil.example"},403)):
                                with self.assertRaises(HTTPError) as err:
                                    post("/api/inbox/reply",reply,invalid)
                                self.assertEqual(err.exception.code,code)
                            send.assert_not_called()
                            with post("/api/inbox/reply",reply,headers) as r:
                                self.assertTrue(json.load(r)["ok"])
                            send.assert_called_once_with(wb,1,"c:1","答复","a"*32)
                        with patch.object(wb.comment_inbox,"send_reply",return_value={"status":"done"}) as send:
                            payload={"work_id":1,"comment_id":"a","content":"测试答复","submission_id":"b"*32}
                            with post("/api/comment-inbox/send",payload,headers) as r:
                                self.assertEqual(json.load(r)["status"],"done")
                            send.assert_called_once_with(wb,1,"a","测试答复","b"*32)
                        upstream.send_next=threading.Event()
                        stream=Request(base+"/creatorhub/api/dm/stream?account_id=4&hold=1",headers=headers)
                        with OPENER.open(stream,timeout=5) as r:
                            self.assertEqual(r.readline(),b"data: ready\n")
                            with post("/api/session/logout",{},headers) as response:
                                self.assertIn("Max-Age=0",response.headers["Set-Cookie"])
                            upstream.send_next.set()
                            self.assertNotIn(b"private",r.read())
                        with self.assertRaises(HTTPError) as e:
                            OPENER.open(Request(base+"/api/inbox/accounts",headers=headers),timeout=5)
                        self.assertEqual(e.exception.code,401)
                finally:
                    for h in list(wb.logger.handlers):
                        wb.logger.removeHandler(h)
                        h.close()
