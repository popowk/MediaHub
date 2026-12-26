import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import urlencode

from mediahub.web import Workbench, create_server


class WebTest(unittest.TestCase):
    def test_report_client_disconnect_is_not_a_second_response(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            service=Workbench(Path(tmp)/"source.db",Path(tmp)/"data"/"metrics.db",8000)
            with create_server(service,0) as server:
                handler=object.__new__(server.RequestHandlerClass)
                handler.path="/api/report"
                handler.allowed=lambda:True
                handler.dispatch_native=lambda:False
                handler._response_started=True
                handler.response=Mock(side_effect=ConnectionResetError())
                with patch("mediahub.web.bridge_request",return_value=False), \
                        patch.object(service,"report",return_value={}),patch("mediahub.web.log_error") as log:
                    with self.assertRaises(ConnectionResetError):
                        handler.do_GET()
                    handler.response.assert_called_once_with({})
                    log.assert_not_called()

    def test_local_interface_and_access_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "upstream.db"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE accountwork (platform TEXT, account_id INTEGER, "
                           "item_id TEXT, fetched_at TEXT, play_count INTEGER, like_count INTEGER, "
                           "comment_count INTEGER, share_count INTEGER, collect_count INTEGER)")
                db.execute("INSERT INTO accountwork VALUES "
                           "('douyin',1,'video','2026-12-01 00:00:00',100,10,0,0,0)")
            service = Workbench(source, root / "data" / "metrics.db", 8000)
            server = create_server(service, 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = "http://127.0.0.1:" + str(server.server_address[1])
            try:
                with urlopen(base + "/", timeout=5) as response:
                    self.assertIn(b"MediaHub", response.read())
                    self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                # A top-level link from another site or extension may open
                # the shell, but it must never gain cross-origin API access.
                for site in ("cross-site","same-site"):
                    navigation={"Sec-Fetch-Site":site,"Sec-Fetch-Mode":"navigate","Sec-Fetch-Dest":"document"}
                    for path in ("/","/?view=creatorhub"):
                        with urlopen(Request(base+path,headers=navigation),timeout=5) as response:
                            self.assertEqual(response.status,200)
                            self.assertEqual(response.headers["X-Frame-Options"],"DENY")
                    for path,headers in (
                        ("/api/status",navigation),
                        ("/creatorhub/api/accounts",navigation),
                        ("/",{**navigation,"Sec-Fetch-Dest":"iframe"}),
                        ("/",{**navigation,"Sec-Fetch-Mode":"cors"}),
                        ("/",{**navigation,"Origin":"https://other.example"}),
                        ("/",{**navigation,"Host":"other.example"}),
                    ):
                        with self.assertRaises(HTTPError) as denied:
                            urlopen(Request(base+path,headers=headers),timeout=5)
                        self.assertEqual(denied.exception.code,403)
                        denied.exception.close()
                    with self.assertRaises(HTTPError) as denied:
                        urlopen(Request(base+"/api/sync",method="POST",headers={**navigation,"Origin":base}),timeout=5)
                    self.assertEqual(denied.exception.code,403)
                    denied.exception.close()
                with urlopen(base+"/api/http-diagnostics",timeout=5) as response:
                    self.assertGreaterEqual(json.load(response)["access_denied"],14)
                with self.assertRaises(HTTPError) as exc:
                    urlopen(Request(base + "/api/sync", method="POST"), timeout=5)
                self.assertEqual(exc.exception.code, 403)
                with self.assertRaises(HTTPError) as exc:
                    urlopen(Request(base + "/api/status", headers={"Host":"example.com"}), timeout=5)
                self.assertEqual(exc.exception.code, 403)
                with urlopen(Request(base + "/api/sync", method="POST",
                                     headers={"Origin":base}), timeout=5) as response:
                    self.assertEqual(json.load(response)["status"], "ok")
                with closing(sqlite3.connect(source)) as db, db:
                    db.execute("UPDATE accountwork SET play_count=150, fetched_at='2026-12-02 00:00:00'")
                with urlopen(Request(base + "/api/sync", method="POST",
                                     headers={"Origin":base}), timeout=5) as response:
                    self.assertEqual(json.load(response)["processed"], 1)
                q = urlencode({"start":"2026-12-01T00:00:00Z","end":"2026-12-02T00:00:00Z"})
                with urlopen(base + "/api/report?" + q, timeout=5) as response:
                    report = json.load(response)
                    self.assertEqual(report["totals"]["plays"]["delta"], 50)
                    self.assertIsNone(report["totals"]["comments"]["delta"])
                with urlopen(base + "/api/export?" + q, timeout=5) as response:
                    self.assertIn("attachment", response.headers["Content-Disposition"])
                    self.assertIn("observed", response.read().decode("utf-8-sig"))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                # Release rotating log handles before Windows removes temp dir.
                for handler in list(service.logger.handlers):
                    service.logger.removeHandler(handler)
                    handler.close()

    def test_maintenance_stage_endpoint_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            service=Workbench(root/"upstream.db",root/"data"/"metrics.db",8000)
            server=create_server(service,0)
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            base="http://127.0.0.1:"+str(server.server_address[1])
            def post(action,payload):
                request=Request(base+"/api/maintenance/"+action,method="POST",
                                headers={"Origin":base,"Content-Type":"application/json"},
                                data=json.dumps(payload).encode())
                with urlopen(request,timeout=5) as response:
                    return json.load(response)
            args={"channel":"dev","proxy":"https://mirror.example"}
            staged={"available":True,"staged":True,"filename":"v0.1.145-dev-abcdef012345.zip"}
            try:
                with patch("mediahub.web.stage_update",side_effect=[RuntimeError("update size mismatch"),staged]) as stage:
                    with self.assertRaises(HTTPError) as exc:
                        post("stage",args)
                    self.assertEqual(exc.exception.code,502)
                    with exc.exception as response:
                        error=json.load(response)
                    self.assertEqual(error["detail"]["exception"],"RuntimeError")
                    self.assertIsNone(service.last_update)
                    self.assertEqual(post("stage",args),staged)
                    stage.assert_called_with(root/"data","dev","https://mirror.example")
                    self.assertEqual(stage.call_count,2)
                    self.assertEqual(service.last_update,staged)
                with patch("mediahub.web.release",return_value={"available":False}) as release:
                    self.assertEqual(post("check",args),{"available":False})
                    release.assert_called_once_with("dev")
                self.assertEqual(post("preferences",args),args)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                for handler in list(service.logger.handlers):
                    service.logger.removeHandler(handler)
                    handler.close()
