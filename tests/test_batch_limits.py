"""HTTP size and item-count boundaries for the inbox bulk actions."""
from contextlib import closing
from http.client import HTTPConnection
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest

from mediahub.comment_inbox import CommentInbox
from mediahub.interaction_probe import InteractionProbe
from mediahub.web import create_server


COMMENTS = "/api/comment-inbox/handle-page"
EVENTS = "/api/interaction-inbox/mark-batch"


def encode(payload):
    # Match the workbench's JSON.stringify and UTF-8 request body.
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class BatchLimitHTTPTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name)/"catalog.db"
        self.local = Path(tmp.name)/"inbox.db"
        work = "7490000000000000001"
        self.items = [{"platform": "douyin", "account_id": 1, "item_id": work, "work_id": 7,
                       "comment_id": str(7480000000000000000 + i)} for i in range(200)]
        self.events = [{"platform": "douyin", "account_id": 1, "event_id": "测"*157 + f"{i:03d}"}
                       for i in range(100)]
        with closing(sqlite3.connect(source)) as db, db:
            db.executescript("""
                CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform,alias,nickname,group_name,
                    status,account_role,follower_count,aweme_count);
                INSERT INTO douyinaccount(id,platform,status) VALUES(1,'douyin','active');
                CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform,account_id,item_id,desc,
                    comment_count,create_time);
                CREATE TABLE commentrecord(id INTEGER PRIMARY KEY,platform,watch_id,aweme_id,
                    comment_id,text,user_nickname,create_time,reply_to);
            """)
            db.execute("INSERT INTO accountwork VALUES(7,'douyin',1,?,'',200,1)", (work,))
            db.executemany("""INSERT INTO commentrecord(platform,watch_id,aweme_id,comment_id,text,
                user_nickname,create_time,reply_to) VALUES('douyin',0,?,?,'','',1,'')""",
                ((work, item["comment_id"]) for item in self.items))
        service = SimpleNamespace(source=source, comment_inbox=CommentInbox(self.local),
                                  interaction_probe=InteractionProbe(self.local), shared_ai=None,
                                  logger=logging.getLogger(__name__), upstream_port=0)
        with closing(sqlite3.connect(self.local)) as db, db:
            db.executemany("""INSERT INTO interaction_event(platform,account_id,event_id,category,
                event_time,actor,title,body,note_id,note_title)
                VALUES('douyin',1,?,'likes',1,'','','','','')""",
                ((event["event_id"],) for event in self.events))
        server = create_server(service, 0, configure_bridge=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def post(self, path, body, *, declared_length=None):
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if declared_length is not None:
            headers["Content-Length"] = str(declared_length)
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request("POST", path, body=body, headers=headers)
            with conn.getresponse() as response:
                return response.status, json.load(response)

    def test_full_pages_are_handled_through_http(self):
        comments = encode({"items": self.items})
        events = encode({"events": self.events, "handled": True})
        self.assertGreater(len(comments), 16 * 1024)
        self.assertGreater(len(events), 16 * 1024)
        self.assertEqual(self.post(COMMENTS, comments), (200, {"handled": 200}))
        self.assertEqual(self.post(EVENTS, events), (200, {"handled": True, "selected": 100, "changed": 100}))
        with closing(sqlite3.connect(self.local)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM comment_inbox_handled").fetchone()[0], 200)
            self.assertEqual(db.execute("SELECT count(*) FROM interaction_event WHERE handled_at IS NOT NULL").fetchone()[0], 100)

    def test_limits_apply_only_to_full_page_routes_and_counts_stay_bounded(self):
        cases = [(COMMENTS, {"items": self.items + self.items[:1]}, "请选择本页评论"),
                 (EVENTS, {"events": self.events + self.events[:1], "handled": True}, "每次请选择1至100条互动消息")]
        for path, payload, reason in cases:
            with self.subTest(path=path):
                self.assertEqual(self.post(path, encode(payload)), (400, {"error": reason}))
        # A rejected length must return before attempting a body read.
        for path, limit in [(COMMENTS, 1024 * 1024), (EVENTS, 256 * 1024),
                            ("/api/comment-inbox/mark", 16 * 1024),
                            ("/api/interaction-inbox/mark", 16 * 1024)]:
            with self.subTest(path=path, limit=limit):
                self.assertEqual(self.post(path, b"", declared_length=limit+1),
                                 (400, {"error": "invalid body length"}))
        with closing(sqlite3.connect(self.local)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM comment_inbox_handled").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM interaction_event WHERE handled_at IS NOT NULL").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
