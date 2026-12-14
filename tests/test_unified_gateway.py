import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request,build_opener,ProxyHandler
from mediahub.web import Workbench,create_server
from mediahub.shared_ai import PREFIX,CHANNEL_NAME
from mediahub.ai import ModelConfig,NoRedirect
from mediahub.native_gateway import adapt_text,embed_document
from mediahub.access import Access

OPENER=build_opener(ProxyHandler({}),NoRedirect())

@contextmanager
def running(server):
    worker=threading.Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:
        yield "http://127.0.0.1:"+str(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        worker.join(3)

class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def output(self,data,status=200,content_type="application/json"):
        raw=data if isinstance(data,bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def do_GET(self):
        if self.path=="/health":
            self.output({"status":"ok"})
        elif self.path=="/":
            self.output('<html><head><script src="/static/app.js"></script></head><body><header><span class="brand-sub">重复说明</span><button id="theme-cycle-btn">主题</button></header>CreatorHub<nav id="main-sidebar"><button class="navitem" data-tab="accounts">账号</button><button class="navitem" data-tab="remix-studio">视频二创</button><button class="navitem" data-tab="collections">关键词采集</button><button class="navitem" data-tab="notifications">通知渠道</button></nav><section data-panel="notifications"><div data-section="webhooks">Webhook</div></section><section data-panel="collections">采集</section><input id="draft"><button id="go">Fetch</button><div id="result"></div></body></html>'.encode("utf-8"),content_type="text/html")
        elif self.path=="/api/settings/failure?token=secret":
            self.output({"detail":"private secret body"},500)
        elif self.path=="/api/thumb?fixture=short":
            self.send_response(200)
            self.send_header("Content-Type","image/jpeg")
            self.send_header("Content-Length","20")
            self.end_headers()
            self.wfile.write(b"short")
        elif self.path=="/api/thumb?fixture=chunked":
            self.send_response(200)
            self.send_header("Content-Type","image/jpeg")
            self.send_header("Transfer-Encoding","chunked")
            self.send_header("Content-Length","999")
            self.end_headers()
            self.wfile.write(b"4\r\nfake\r\n3\r\njpg\r\n0\r\n\r\n")
        elif self.path=="/api/thumb?fixture=ok":
            self.output(b"fakejpg",content_type="image/jpeg")
        elif self.path.startswith("/api/dm/stream?"):
            self.output(b"event: ready\ndata: {}\n\n",content_type="text/event-stream")
        elif self.path=="/api/browser-runtimes":
            self.output({"runtimes":[]})
        elif self.path=="/static/submissions.js":
            self.output(b"function supports(path, options) { return /^\\/api\\//.test(path); }",content_type="text/javascript")
        elif self.path=="/static/app.js":
            self.output(b'document.addEventListener("DOMContentLoaded",()=>{document.querySelector("#go").onclick=async()=>{const r=await fetch("/api/settings");document.querySelector("#result").textContent=(await r.json()).path;};});',content_type="text/javascript")
        else:
            self.output({"path":self.path,"host":self.headers.get("Host")})
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers.get("Content-Length","0"))))
        self.server.received.append((self.path,body,self.headers.get("Authorization"),self.headers.get("Origin")))
        self.server.forwarded={k:self.headers.get(k) for k in ("X-CreatorHub-Admin-Token","X-CreatorHub-Actor","Idempotency-Key")}
        if self.path.endswith("/chat/completions"):
            if body.get("stream"):
                self.output(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',content_type="text/event-stream")
            else:
                self.output({"choices":[{"message":{"content":"ok"}}]})
        else:
            self.output({"ok":True})
    do_PUT=do_POST

class UnifiedGatewayTest(unittest.TestCase):
    def fixture(self):
        class BurstFixture(ThreadingHTTPServer):
            request_queue_size=128
        server=BurstFixture(("127.0.0.1",0),FixtureHandler)
        server.received=[]
        return server

    def make_workbench(self,root,port):
        service=Workbench(root/"upstream.db",root/"data"/"metrics.sqlite",port)
        self.addCleanup(self.close_logs,service)
        return service

    @staticmethod
    def close_logs(service):
        for h in list(service.logger.handlers):
            service.logger.removeHandler(h)
            h.close()

    def test_one_public_port_with_scoped_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            upstream=self.fixture()
            with running(upstream):
                wb=self.make_workbench(Path(tmp),upstream.server_address[1])
                with running(create_server(wb,0)) as base:
                    for route in ("/api/catalog/keywords","/api/catalog/keyword-results?job=1"):
                        with self.assertRaises(HTTPError) as err:
                            OPENER.open(base+route,timeout=5)
                        self.assertEqual(err.exception.code,404)
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(Request(base+"/api/catalog/create-keyword",method="POST",data=b"{}",headers={"Origin":base}),timeout=5)
                    self.assertEqual(err.exception.code,404)
                    with OPENER.open(base+"/",timeout=5) as r:
                        self.assertIn(b"MediaHub",r.read())
                        self.assertIn("frame-src 'self'",r.headers["Content-Security-Policy"])
                    with self.assertRaises(HTTPError) as redirect:
                        OPENER.open(base+"/creatorhub",timeout=5)
                    self.assertEqual(redirect.exception.code,302)
                    self.assertEqual(redirect.exception.headers["Location"],"/?view=creatorhub")
                    with OPENER.open(base+"/creatorhub/",timeout=5) as r:
                        raw=r.read()
                        self.assertIn(b"/creatorhub/static/app.js",raw)
                        self.assertIn(b"mediahub-embed-style",raw)
                        self.assertIn(b"mediahub-native-transport",raw)
                        self.assertIn(b"CreatorHub",raw)
                        self.assertEqual(r.headers["X-Frame-Options"],"SAMEORIGIN")
                    with OPENER.open(base+"/creatorhub/static/app.js",timeout=5) as r:
                        self.assertIn(b'fetch("/creatorhub/api/settings")',r.read())
                    with OPENER.open(base+"/creatorhub/api/settings",timeout=5) as r:
                        self.assertEqual(json.load(r)["path"],"/creatorhub/api/settings")
                    req=Request(base+"/creatorhub/api/settings",method="PUT",data=b'{}',
                                headers={"Origin":base,"Content-Type":"application/json","X-CreatorHub-Admin-Token":"local-token","X-CreatorHub-Actor":"creatorhub-web","Idempotency-Key":"a"*32})
                    with OPENER.open(req,timeout=5) as r:
                        self.assertTrue(json.load(r)["ok"])
                    self.assertEqual(upstream.received[-1][3],"http://127.0.0.1:"+str(wb.upstream_port))
                    self.assertEqual(upstream.forwarded,{"X-CreatorHub-Admin-Token":"local-token","X-CreatorHub-Actor":"creatorhub-web","Idempotency-Key":"a"*32})
                    with OPENER.open(base+"/creatorhub/static/submissions.js",timeout=5) as r:
                        self.assertIn(b"path=path.slice(11)",r.read())
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(base+"/creatorhub/api/settings/failure?token=secret",timeout=5)
                    self.assertEqual(err.exception.code,500)
                    log="\n".join(wb.logs.read())
                    self.assertIn("GET /api/settings/:id",log)
                    self.assertIn("HTTP 500",log)
                    self.assertNotIn("secret",log)
                    self.assertNotIn("local-token",log)
                    for headers in ({"Origin":"https://evil.example"},{"Host":"evil.example"},{"Sec-Fetch-Site":"cross-site"}):
                        with self.assertRaises(HTTPError) as err:
                            OPENER.open(Request(base+"/creatorhub/api/settings",headers=headers),timeout=5)
                        self.assertEqual(err.exception.code,403)
                    for path in ("/creatorhub/_mediahub_ai/v1/models","/creatorhub/api/%2e%2e/health"):
                        with self.assertRaises(HTTPError) as err:
                            OPENER.open(base+path,timeout=5)
                        self.assertEqual(err.exception.code,404)
                    self.close_logs(wb)

    def test_gateway_unexpected_readiness_error_has_http_response_and_safe_log(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp=temporary.name
        wb=self.make_workbench(Path(tmp),65534)
        with running(create_server(wb,0)) as base:
            with patch.object(wb.upstream_status,"status",side_effect=RuntimeError("secret internal value")):
                for path in ("/api/settings/engine","/api/douyin/open-cli/status","/api/settings/transport-matrix","/api/matrix/overview?platform=douyin","/api/dm/inbox?account_id=secret"):
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(base+"/creatorhub"+path,timeout=5)
                    self.assertEqual(err.exception.code,502)
                    data=json.load(err.exception)
                    self.assertEqual(data["diagnostics"]["exception"],"RuntimeError")
                    self.assertNotIn("secret",str(data))
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(Request(base+"/creatorhub/api/announcements/refresh?force=0",method="POST",data=b"{}",headers={"Origin":base}),timeout=5)
                self.assertEqual(err.exception.code,502)
            with patch.object(wb.upstream_status,"status",return_value={"ready":False}):
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(base+"/creatorhub/api/settings/engine",timeout=5)
                self.assertEqual(err.exception.code,503)
            log="\n".join(wb.logs.read())
            self.assertIn("GET /api/settings/engine",log)
            self.assertIn("RuntimeError",log)
            self.assertNotIn("secret",log)

    def test_backup_cleanup_http_requires_confirmation_and_preserves_latest(self):
        from mediahub.backup import list_backups
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root=Path(temporary.name)
        wb=self.make_workbench(root,65534)
        for n in range(1,6):
            ident=f"2026120{n}T000000Z-aaaaaaaa"
            folder=wb.destination.parent/"backups"/ident
            folder.mkdir(parents=True)
            (folder/"manifest.json").write_text(json.dumps({"id":ident,"created_at":f"2026-12-0{n}T00:00:00+00:00","files":[]}))
        with running(create_server(wb,0)) as base:
            def post(path,payload):
                req=Request(base+path,method="POST",data=json.dumps(payload).encode(),
                            headers={"Origin":base,"Content-Type":"application/json"})
                with OPENER.open(req,timeout=5) as r:
                    return json.load(r)
            with self.assertRaises(HTTPError) as err:
                post("/api/maintenance/backup-cleanup",{})
            self.assertEqual(err.exception.code,400)
            self.assertEqual(len(list_backups(wb.destination.parent)),5)
            with patch.object(wb.handoff,"status",return_value={"state":"queued","action":"restore"}):
                with self.assertRaises(HTTPError) as err:
                    post("/api/maintenance/backup-cleanup",{"confirm":True})
                self.assertEqual(err.exception.code,409)
            result=post("/api/maintenance/backup-cleanup",{"confirm":True})
            self.assertEqual(result["remaining"],3)
            self.assertEqual(len(result["removed"]),2)
            result=post("/api/maintenance/backup-delete",{"confirm":True,"id":"20261203T000000Z-aaaaaaaa"})
            self.assertEqual(result["remaining"],2)
            with self.assertRaises(HTTPError) as err:
                post("/api/maintenance/backup-delete",{"confirm":True,"id":"20261205T000000Z-aaaaaaaa"})
            self.assertEqual(err.exception.code,400)
            self.assertTrue(wb.destination.is_file())
            with OPENER.open(base+"/api/maintenance",timeout=5) as response:
                self.assertEqual(json.load(response)["backup_total"],2)

    def test_concurrent_workspaces_and_global_dispatch_exception(self):
        from concurrent.futures import ThreadPoolExecutor
        import sqlite3
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root=Path(temporary.name)
        upstream=self.fixture()
        with running(upstream):
            wb=self.make_workbench(root,upstream.server_address[1])
            db=sqlite3.connect(wb.source)
            try:
                db.execute("CREATE TABLE douyinaccount(id INTEGER,platform TEXT,nickname TEXT,alias TEXT,group_name TEXT,status TEXT,account_role TEXT,follower_count INTEGER,aweme_count INTEGER)")
                db.execute("INSERT INTO douyinaccount VALUES(1,'douyin','test','','','active','hybrid',10,1)")
                db.commit()
            finally:
                db.close()
            server=create_server(wb,0)
            self.assertGreaterEqual(server.request_queue_size,128)
            with running(server) as base:
                # Exercise both workspaces in a burst, not sequentially.
                paths=["/api/catalog/accounts","/health","/creatorhub/api/settings/engine",
                       "/creatorhub/api/settings/transport-matrix","/creatorhub/api/accounts",
                       "/creatorhub/api/matrix/accounts"]*6
                def read(path):
                    with build_opener(ProxyHandler({}),NoRedirect()).open(base+path,timeout=15) as r:
                        return r.status,json.load(r)
                with ThreadPoolExecutor(max_workers=24) as pool:
                    results=list(pool.map(read,paths))
                self.assertTrue(all(status==200 for status,data in results))
                self.assertEqual(results[0][1][0]["id"],1)
                with patch("mediahub.web.bridge_request",side_effect=RuntimeError("private test payload")):
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(base+"/api/catalog/accounts",timeout=5)
                    self.assertEqual(err.exception.code,500)
                    data=json.load(err.exception)
                    self.assertEqual(data["detail"]["exception"],"RuntimeError")
                    self.assertNotIn("private test payload",str(data))
                self.assertEqual(read("/api/catalog/accounts")[1][0]["id"],1)

    def test_gateway_capacity_keeps_local_health_available(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp=temporary.name
        upstream=self.fixture()
        with running(upstream):
            wb=self.make_workbench(Path(tmp),upstream.server_address[1])
            server=create_server(wb,0)
            with running(server) as base:
                for _ in range(server.max_native):
                    self.assertTrue(server.native_slots.acquire(blocking=False))
                try:
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(base+"/creatorhub/api/matrix/accounts",timeout=5)
                    self.assertEqual(err.exception.code,503)
                    err.exception.close()
                    with OPENER.open(base+"/health",timeout=5) as response:
                        self.assertEqual(json.load(response)["status"],"ok")
                    with OPENER.open(base+"/api/http-diagnostics",timeout=5) as response:
                        self.assertEqual(json.load(response)["native_busy"],1)
                finally:
                    for _ in range(server.max_native):
                        server.native_slots.release()
                with OPENER.open(base+"/creatorhub/api/matrix/accounts",timeout=5) as response:
                    self.assertEqual(response.status,200)

    def test_dm_stream_capacity_is_independent_of_native_reads(self):
        from mediahub.native_gateway import safe_route
        self.assertEqual(safe_route("/creatorhub/api/dm/stream"),"/creatorhub/api/dm/stream")
        self.assertEqual(safe_route("/creatorhub/api/dm/private-customer-id"),"/creatorhub/api/dm/:id")
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp=temporary.name
        upstream=self.fixture()
        with running(upstream):
            wb=self.make_workbench(Path(tmp),upstream.server_address[1])
            server=create_server(wb,0)
            with running(server) as base:
                for _ in range(server.max_native_streams):
                    self.assertTrue(server.native_stream_slots.acquire(blocking=False))
                try:
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(base+"/creatorhub/api/dm/stream?account_id=1",timeout=5)
                    self.assertEqual(err.exception.code,503)
                    err.exception.close()
                    with OPENER.open(base+"/creatorhub/api/dm/messages?account_id=1",timeout=5) as response:
                        self.assertEqual(response.status,200)
                    with OPENER.open(base+"/api/http-diagnostics",timeout=5) as response:
                        stats=json.load(response)
                        self.assertEqual(stats["native_stream_busy"],1)
                        self.assertEqual(stats["native_busy"],0)
                finally:
                    for _ in range(server.max_native_streams):
                        server.native_stream_slots.release()
                # The client can receive response headers before the previous
                # native handler returns and releases its semaphore in finally.
                # Wait for that real release, not a scheduling assumption.
                acquired=0
                try:
                    for _ in range(server.max_native):
                        self.assertTrue(server.native_slots.acquire(timeout=3))
                        acquired+=1
                    with OPENER.open(base+"/creatorhub/api/dm/stream?account_id=1",timeout=5) as response:
                        self.assertIn(b"event: ready",response.read())
                finally:
                    for _ in range(acquired):
                        server.native_slots.release()

    def test_native_stream_distinguishes_upstream_and_browser_reset(self):
        from unittest.mock import MagicMock
        from mediahub.native_gateway import _native_request
        for upstream_reset in (True,False):
            with self.subTest(upstream_reset=upstream_reset):
                handler=MagicMock()
                handler.path="/creatorhub/api/dm/stream?account_id=1"
                handler.command="GET"
                handler.headers={}
                handler._response_started=False
                wb=MagicMock()
                wb.upstream_port=12345
                wb.upstream_status.status.return_value={"ready":True}
                access=MagicMock(lan=False)
                with patch("mediahub.native_gateway.http.client.HTTPConnection") as conn, patch("mediahub.native_gateway.record") as diagnostic:
                    response=conn.return_value.getresponse.return_value
                    response.status=200
                    response.length=None
                    response.getheader.side_effect=lambda k,d="": "text/event-stream" if k=="Content-Type" else d
                    response.getheaders.return_value=[]
                    if upstream_reset:
                        response.read1.side_effect=ConnectionResetError
                    else:
                        response.read1.return_value=b"data: {}\\n\\n"
                        handler.wfile.write.side_effect=BrokenPipeError
                    self.assertTrue(_native_request(handler,wb,access))
                    handler.trace_stage.assert_called_with("upstream_body" if upstream_reset else "stream_client_closed",
                        error="ConnectionResetError" if upstream_reset else "BrokenPipeError")
                    self.assertEqual(diagnostic.call_count,int(upstream_reset))
                    conn.return_value.close.assert_called_once()
                    handler.response.assert_not_called()

    def test_native_upstream_timeout_returns_gateway_timeout_without_replay(self):
        from unittest.mock import MagicMock
        from mediahub.native_gateway import _native_request
        handler=MagicMock()
        handler.path="/creatorhub/api/dm/1"
        handler.command="GET"
        handler.headers={}
        handler._response_started=False
        wb=MagicMock()
        wb.upstream_port=12345
        wb.upstream_status.status.return_value={"ready":True}
        with patch("mediahub.native_gateway.http.client.HTTPConnection") as conn, patch("mediahub.native_gateway.record",return_value={}), patch("mediahub.native_gateway.display",return_value="timeout"):
            conn.return_value.getresponse.side_effect=TimeoutError
            self.assertTrue(_native_request(handler,wb,MagicMock(lan=False)))
            handler.response.assert_called_once_with({"detail":"timeout","error":"timeout","diagnostics":{}},504)
            conn.return_value.request.assert_called_once()
            conn.return_value.close.assert_called_once()

    def test_native_read_waits_briefly_for_capacity_without_replay(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp=temporary.name
        upstream=self.fixture()
        with running(upstream):
            wb=self.make_workbench(Path(tmp),upstream.server_address[1])
            server=create_server(wb,0)
            with running(server) as base:
                for _ in range(server.max_native):
                    self.assertTrue(server.native_slots.acquire(blocking=False))
                # The read may wait briefly for a free slot; unrelated
                # loopback health remains available.
                timer=threading.Timer(0.15,server.native_slots.release)
                timer.start()
                try:
                    with OPENER.open(base+"/creatorhub/api/matrix/accounts",timeout=5) as response:
                        self.assertEqual(response.status,200)
                finally:
                    timer.join()
                    for _ in range(server.max_native-1):
                        server.native_slots.release()

    def test_worker_exhaustion_returns_http_and_recovers(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp=temporary.name
        wb=self.make_workbench(Path(tmp),1)
        server=create_server(wb,0)
        with running(server) as base:
            for _ in range(server.max_workers):
                self.assertTrue(server.worker_slots.acquire(blocking=False))
            try:
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(base+"/health",timeout=5)
                self.assertEqual(err.exception.code,503)
                self.assertEqual(json.load(err.exception),{"error":"busy"})
                err.exception.close()
            finally:
                for _ in range(server.max_workers):
                    server.worker_slots.release()
            with OPENER.open(base+"/health",timeout=5) as response:
                self.assertEqual(json.load(response)["status"],"ok")
            with patch("mediahub.web.threading.Thread.start",side_effect=RuntimeError("test thread limit")):
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(base+"/health",timeout=5)
                self.assertEqual(err.exception.code,503)
                err.exception.close()
            with OPENER.open(base+"/api/http-diagnostics",timeout=5) as response:
                stats=json.load(response)
                self.assertEqual(stats["rejected"],1)
                self.assertEqual(stats["thread_errors"],1)

    def test_dispatch_timeout_and_buffered_header_failure_return_http(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp=temporary.name
        wb=self.make_workbench(Path(tmp),1)
        with running(create_server(wb,0)) as base:
            with patch("mediahub.web.bridge_request",side_effect=TimeoutError("test timeout")):
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(base+"/api/status",timeout=5)
                self.assertEqual(err.exception.code,504)
                self.assertEqual(json.load(err.exception)["detail"]["exception"],"TimeoutError")
                err.exception.close()
            def fail_after_status(handler,shared):
                handler.send_response(200)
                handler.send_header("X-Test","discard")
                raise RuntimeError("test before headers")
            with patch("mediahub.web.bridge_request",side_effect=fail_after_status):
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(base+"/api/status",timeout=5)
                self.assertEqual(err.exception.code,500)
                self.assertIsNone(err.exception.headers.get("X-Test"))
                self.assertEqual(json.load(err.exception)["detail"]["exception"],"RuntimeError")
                err.exception.close()
            with OPENER.open(base+"/health",timeout=5) as response:
                self.assertEqual(response.status,200)

    def test_browser_trace_correlates_retry_and_truncated_body(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        upstream=self.fixture()
        with running(upstream):
            wb=self.make_workbench(Path(temporary.name),upstream.server_address[1])
            server=create_server(wb,0)
            with running(server) as base:
                failed="a"*24
                succeeded="b"*24
                headers={"X-MediaHub-Trace":failed}
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(Request(base+"/creatorhub/api/thumb?fixture=short",headers=headers),timeout=5)
                self.assertEqual(err.exception.code,502)
                err.exception.close()
                with OPENER.open(Request(base+"/creatorhub/api/proxies?secret=never-log",headers={"X-MediaHub-Trace":succeeded}),timeout=5) as response:
                    self.assertEqual(response.status,200)
                events=[{"id":failed,"kind":"network_error","route":"/creatorhub/api/thumb?secret=never-log","elapsed_ms":123},
                        {"id":succeeded,"kind":"retry_ok","route":"/creatorhub/api/proxies","elapsed_ms":45},
                        {"id":"c"*24,"kind":"resource_error","route":"/creatorhub/api/thumb","elapsed_ms":0}]
                def report():
                    return OPENER.open(Request(base+"/api/http-diagnostics/browser",
                        data=json.dumps(events).encode(),method="POST",
                        headers={"Origin":base,"Content-Type":"application/json"}),timeout=5)
                with patch.object(server,"schedule_probe") as probe:
                    with report() as response:
                        self.assertEqual(response.status,200)
                    probe.assert_called_once()
                with OPENER.open(base+"/api/http-diagnostics",timeout=5) as response:
                    transport=json.load(response)["transport"]
                self.assertEqual(transport["browser_events"],3)
                failure,retry,resource=transport["recent"]
                self.assertEqual(failure["server"]["error"],"IncompleteRead")
                self.assertEqual(failure["server"]["expected"],20)
                self.assertEqual(failure["server"]["upstream_bytes"],5)
                self.assertEqual(retry["server"]["status"],200)
                self.assertEqual(retry["server"]["stage"],"complete")
                self.assertTrue(resource["candidates"])
                self.assertNotIn("never-log",json.dumps(transport))
                with self.assertRaises(HTTPError) as denied:
                    OPENER.open(Request(base+"/api/http-diagnostics/browser",data=b"[]",method="POST",
                        headers={"Origin":"https://other.example","Content-Type":"application/json"}),timeout=5)
                self.assertEqual(denied.exception.code,403)
                denied.exception.close()

    def test_thumbnail_length_is_verified_before_response(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        upstream=self.fixture()
        with running(upstream):
            wb=self.make_workbench(Path(temporary.name),upstream.server_address[1])
            with running(create_server(wb,0)) as base:
                with self.assertRaises(HTTPError) as err:
                    OPENER.open(base+"/creatorhub/api/thumb?fixture=short",timeout=5)
                self.assertEqual(err.exception.code,502)
                self.assertEqual(json.load(err.exception)["diagnostics"]["exception"],"IncompleteRead")
                err.exception.close()
                for fixture in ("ok","chunked"):
                    with OPENER.open(base+"/creatorhub/api/thumb?fixture="+fixture,timeout=5) as response:
                        self.assertEqual(response.status,200)
                        self.assertEqual(response.headers.get("Content-Length"),"7")
                        self.assertEqual(response.read(),b"fakejpg")

    def test_rewrite_only_root_urls(self):
        raw=b'fetch("/api/accounts");const u="https://example.com/api/test";const m="/creatorhub/api/accounts";'
        result=adapt_text(raw,"text/javascript")
        self.assertIn(b'fetch("/creatorhub/api/accounts")',result)
        self.assertIn(b"https://example.com/api/test",result)
        self.assertNotIn(b"/creatorhub/creatorhub",result)
        self.assertFalse(Access().native_lan)
        html=b"<html><head></head><body>CreatorHub</body></html>"
        self.assertIn(b"mediahub-embed-style",embed_document(html))
        self.assertIn(b"CreatorHub",embed_document(html))
        self.assertEqual(embed_document(b"not html"),b"not html")

    def test_bridge_auth_actual_model_and_streaming(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider=self.fixture()
            with running(provider) as endpoint:
                wb=self.make_workbench(Path(tmp),65534)
                with running(create_server(wb,0)) as base,patch.object(wb.settings,"get",return_value=ModelConfig(endpoint+"/v1","chosen-model","real-provider-key","high")):
                    token=wb.shared_ai.token
                    url=base+PREFIX
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(url+"/models",timeout=5)
                    self.assertEqual(err.exception.code,403)
                    with OPENER.open(Request(url+"/models",headers={"Authorization":"Bearer "+token}),timeout=5) as r:
                        self.assertEqual(json.load(r)["data"][0]["id"],"chosen-model")
                    for stream in (False,True):
                        data={"model":"another-model","messages":[{"role":"user","content":"test"}],"stream":stream}
                        req=Request(url+"/chat/completions",data=json.dumps(data).encode(),
                                    headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
                        with OPENER.open(req,timeout=5) as r:
                            raw=r.read()
                            self.assertIn(b"ok",raw)
                            if stream:
                                self.assertIn(b"[DONE]",raw)
                        path,body,key,origin=provider.received[-1]
                        self.assertEqual(path,"/v1/chat/completions")
                        self.assertEqual(body["model"],"chosen-model")
                        self.assertEqual(body["reasoning_effort"],"high")
                        self.assertEqual(key,"Bearer real-provider-key")
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(Request(url+"/models",headers={"Authorization":"Bearer "+token,"Origin":base}),timeout=5)
                    self.assertEqual(err.exception.code,403)
                    self.close_logs(wb)

    def test_sync_dedicated_channel_preserves_unrelated_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb=self.make_workbench(Path(tmp),12345)
            ai=wb.shared_ai
            ai.configure(8001)
            old={"id":"old","display_name":"原模型","base_url":"https://old.example/v1"}
            current={"active_channel_id":"old","channels":[old]}
            copy={"enabled":False,"source":"custom","channel_id":"","model_override":"old","custom_prompt":"keep"}
            calls=[]
            def fake(port,path,payload=None,method="POST"):
                calls.append((path,payload,method))
                if path=="/api/agent/channels" and method=="GET":
                    return current
                if path=="/api/agent/channels" and method=="POST":
                    entry={**payload,"id":"shared"}
                    current["channels"].append(entry)
                    return {"channel":entry}
                if path.endswith("/activate"):
                    current["active_channel_id"]="shared"
                    return {}
                if path=="/api/settings" and method=="GET":
                    return {"ai_config":copy}
                if path=="/api/settings" and method=="PUT":
                    copy.update(payload["ai_config"])
                    return {}
                self.fail(path)
            with patch("mediahub.shared_ai.catalog.call",side_effect=fake):
                cfg=ModelConfig("https://model.example/v1","model","real-key")
                ai.sync(cfg)
                ai.sync(cfg)
            self.assertEqual(current["active_channel_id"],"shared")
            self.assertEqual(current["channels"][0],old)
            self.assertEqual(current["channels"][1]["display_name"],CHANNEL_NAME)
            self.assertEqual(current["channels"][1]["api_key"],ai.token)
            self.assertNotIn("real-key",str(calls))
            self.assertFalse(copy["enabled"])
            self.assertEqual(copy["custom_prompt"],"keep")
            self.assertEqual(copy["channel_id"],"shared")
            self.assertEqual(len([c for c in calls if c[2]=="POST" and c[0]=="/api/agent/channels"]),1)
            self.close_logs(wb)

    def test_native_lan_is_explicit_and_authenticated(self):
        # Exercise gateway admission on the loopback test transport. Production
        # Access.wrap always requires TLS in actual LAN mode.
        import base64
        class TestLan(Access):
            @property
            def lan(self):
                return True
            def origin(self,port):
                return "http://127.0.0.1:"+str(port)
            def wrap(self,server):
                return server
        authorization="Basic "+base64.b64encode(b"admin:testing-long-password").decode()
        with tempfile.TemporaryDirectory() as tmp:
            upstream=self.fixture()
            with running(upstream):
                wb=self.make_workbench(Path(tmp),upstream.server_address[1])
                for enabled in (False,True):
                    access=TestLan(password="testing-long-password",native_lan=enabled)
                    with running(create_server(wb,0,access)) as base:
                        url=base+"/creatorhub/"
                        with self.assertRaises(HTTPError) as err:
                            OPENER.open(url,timeout=5)
                        self.assertEqual(err.exception.code,401)
                        req=Request(url,headers={"Authorization":authorization})
                        if enabled:
                            with OPENER.open(req,timeout=5) as r:
                                self.assertIn(b"CreatorHub",r.read())
                            with OPENER.open(Request(base+"/creatorhub/api/browser-runtimes",headers={"Authorization":authorization}),timeout=5) as r:
                                self.assertEqual(json.load(r)["runtimes"],[])
                            with self.assertRaises(HTTPError) as err:
                                OPENER.open(Request(base+"/creatorhub/api/browser-runtimes",method="POST",data=b"{}",headers={"Authorization":authorization,"Origin":base}),timeout=5)
                            self.assertEqual(err.exception.code,403)
                            for method,path in (
                                ("GET","/api/external-browsers/adspower/profiles"),
                                ("POST","/api/external-browsers/adspower/import-account"),
                                ("POST","/api/external-browsers/adspower/test"),
                                ("PUT","/api/external-browsers/adspower/config"),
                                ("PUT","/api/accounts/1/browser-backend"),
                                ("GET","/api/%65xternal-browsers/adspower/profiles"),
                            ):
                                with self.subTest(path=path),self.assertRaises(HTTPError) as blocked:
                                    OPENER.open(Request(base+"/creatorhub"+path,method=method,
                                        data=None if method=="GET" else b"{}",
                                        headers={"Authorization":authorization,"Origin":base}),timeout=5)
                                self.assertEqual(blocked.exception.code,403)
                        else:
                            with self.assertRaises(HTTPError) as err:
                                OPENER.open(req,timeout=5)
                            self.assertEqual(err.exception.code,403)
                        with self.assertRaises(HTTPError) as err:
                            OPENER.open(Request(base+"/creatorhub/api/login/browser/start",
                                                method="POST",headers={"Origin":base,"Authorization":authorization}),timeout=5)
                        self.assertEqual(err.exception.code,403)
                        with self.assertRaises(HTTPError) as err:
                            OPENER.open(Request(base+"/creatorhub/api/settings",method="PUT",data=b'{}',
                                                headers={"Origin":"http://evil.example","Authorization":authorization}),timeout=5)
                        self.assertEqual(err.exception.code,403)
                self.close_logs(wb)
