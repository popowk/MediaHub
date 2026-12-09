import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import urlencode

from mediahub.web import Workbench, create_server


class WebTest(unittest.TestCase):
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
