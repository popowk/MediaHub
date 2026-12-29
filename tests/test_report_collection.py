import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.comment_inbox import CommentInbox
from mediahub import report_collection as collect


NOW = 1700000000


def stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def row(platform, account, count, **metrics):
    return {"platform": platform, "account_id": str(account), "work_count": count, "metrics": metrics}


def report(*rows, selected=None, end=NOW+60):
    return {"start": stamp(NOW-86400), "end": stamp(end), "accounts": rows,
            "followers": {"accounts": list(rows) if selected is None else selected}}


class ReportCollectionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name)/"upstream.db"
        self.inbox = CommentInbox(Path(tmp.name)/"local.db")
        self.sync = Mock()
        self.sync.cooldowns.return_value = {}
        self.sync.risk_policy.return_value = (True, 900)
        self.sync.connect = self.inbox.connect
        self.sync.submit.return_value = {"accepted": True}
        self.wb = SimpleNamespace(source=self.source, comment_inbox=self.inbox, account_sync=self.sync,
                                  stop_event=threading.Event(), logger=Mock(), upstream_status=Mock())
        self.wb.upstream_status.status.return_value = {"ready": True}
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("""
                CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform,alias,nickname,status,proxy,exit_ip);
                CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform,account_id,item_id,desc,comment_count,create_time);
                CREATE TABLE commentrecord(platform,watch_id,aweme_id,comment_id,create_time);
                CREATE TABLE riskevent(network_key,outcome,occurred_at);
                INSERT INTO douyinaccount VALUES(1,'douyin','','','active','',''),(2,'douyin','','','active','',''),
                                                (3,'xhs','','','active','',''),(4,'kuaishou','','','active','','');
                INSERT INTO accountwork VALUES(10,'douyin',1,'mine','',2,100),(11,'douyin',2,'other','',4,200),
                                              (12,'douyin',1,'duplicate','',9,300),(13,'douyin',2,'duplicate','',9,300),
                                              (14,'douyin',1,'new','',2,1900000000),(15,'xhs',3,'mine','',3,310);
                INSERT INTO commentrecord VALUES('douyin',0,'mine','a',101),('douyin',0,'mine','a',102),
                                                ('douyin',1,'mine','watch',103),('xhs',0,'mine','x',104);
            """)
        with closing(self.inbox.connect()) as db, db:
            db.execute("CREATE TABLE account_sync_run(platform,account_id,started,status)")

    def test_selection_includes_unsampled_account_but_never_widens_empty_group(self):
        a, b = row("douyin", 1, 0), row("kuaishou", 4, 0)
        self.assertEqual(collect._plan(report(a, selected=[]), NOW), {})
        planned = collect._plan(report(a, selected=[b, b]), NOW)
        self.assertEqual(set(planned), {("works", "kuaishou", 4)})
        data = report(a, selected=[b])
        data["platform"] = "xhs"
        self.assertEqual(collect._plan(data, NOW), {})

    def test_uses_backfillable_evidence_and_preserves_xhs_read_and_play_meanings(self):
        x = row("xhs", 3, 175, reads={"end_covered": 175}, plays={"end_covered": 0},
                comments={"end": 0, "end_covered": 175})
        self.assertEqual(collect._plan(report(x), NOW), {})
        x["metrics"]["likes"] = {"end_covered": 60}
        self.assertIn(("works", "xhs", 3), collect._plan(report(x), NOW))
        self.assertEqual(collect._plan(report(x, end=NOW-3600), NOW), {})
        x["metrics"].pop("likes")
        x["metrics"]["reads"]["status_counts"] = {"no_new_observation": 1}
        self.assertIn(("works", "xhs", 3), collect._plan(report(x), NOW))

    def test_old_complete_reads_refresh_only_for_current_account_period(self):
        x = row("xhs", 3, 177, reads={"end_covered":177}, comments={"end":0,"end_covered":177})
        data = report(x)
        data["works"] = [row("xhs", 3, 1, reads={"end":12,"end_at":stamp(NOW-10800)})]
        self.assertIn(("works","xhs",3),collect._plan(data,NOW))
        data["end"] = stamp(NOW-600)
        self.assertFalse(collect._plan(data,NOW))
        data["end"] = stamp(NOW+30)
        data["works"][0]["metrics"]["reads"]["end_at"] = stamp(NOW-900)
        self.assertFalse(collect._plan(data,NOW))

    def test_request_returns_before_io_and_duplicate_calls_share_work(self):
        data = report(row("kuaishou", 4, 0))
        with patch.object(collect.time, "time", return_value=NOW), patch.object(collect.threading, "Thread") as thread:
            with patch.object(collect.catalog, "rows", side_effect=AssertionError("synchronous I/O")):
                self.assertEqual(collect.request_missing(self.wb, data)["state"], "queued")
                self.assertEqual(collect.request_missing(self.wb, data)["state"], "in_progress")
            thread.return_value.start.assert_called_once_with()
            args = thread.call_args.kwargs
            args["target"](*args["args"])
            result = collect.request_missing(self.wb, data)
            self.assertEqual(result, {"state": "cooldown", "queued": 0, "outcomes": {"submitted": 1, "no_due_comments": 1}})
        self.sync.submit.assert_called_once_with(self.wb, 4, "report",
            _accounts=[{"id": 4, "platform": "kuaishou", "status": "active"}])

    def test_ks_report_checks_old_works_but_excludes_reservations(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("""
                ALTER TABLE accountwork ADD COLUMN status TEXT;
                INSERT INTO accountwork VALUES(20,'kuaishou',4,'prior','',2,500,''),
                                              (21,'kuaishou',4,'future','',2,600,'scheduled');
            """)
        from mediahub.metrics import Store
        self.wb.store=Store(self.source.parent/"metrics.db")
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO accountwork VALUES(22,'kuaishou',4,'held','',2,700,'published')")
        self.wb.store.creator_publications(4,{"held":"scheduled"})
        task=("comments","kuaishou",4)
        self.assertIn(task,collect._plan(report(row("kuaishou",4,1,comments={"end":0})),NOW))
        with patch.object(collect.time,"time",return_value=NOW), patch.object(
                self.inbox,"sync",return_value={"state":"partial"}) as sync:
            self.assertEqual(collect._run_job(self.wb,task,(NOW-86400,NOW)),"partial")
            sync.assert_called_once_with(self.wb,20,origin="report")
            self.assertEqual(collect._run_job(self.wb,task,(NOW-86400,NOW)),"no_due_comments")

    def test_comment_gap_is_exact_and_respects_completed_scans_and_account_pause(self):
        task = ("comments", "douyin", 1)
        with patch.object(collect.time, "time", return_value=NOW), patch.object(
                self.inbox, "sync", return_value={"state": "collected"}) as sync:
            self.assertEqual(collect._run_job(self.wb, task, (101,NOW)), "no_due_comments")
            self.assertEqual(collect._run_job(self.wb, task, (1,100)), "no_due_comments")
            self.assertEqual(collect._run_job(self.wb, task, NOW), "collected")
            self.assertEqual(collect._run_job(self.wb, task, NOW), "no_due_comments")
            sync.assert_called_once_with(self.wb, 10, origin="report")
            with closing(self.inbox.connect()) as db, db:
                db.execute("DELETE FROM comment_account_pause")
                db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'mine',0,2,'collected')")
            self.assertEqual(collect._run_job(self.wb, task, NOW), "no_due_comments")
            with closing(self.inbox.connect()) as db, db:
                db.execute("DELETE FROM comment_inbox_scan")
            with closing(sqlite3.connect(self.source)) as db, db:
                db.execute("INSERT INTO commentrecord VALUES('douyin',0,'mine','b',105)")
            self.assertEqual(collect._run_job(self.wb, task, NOW), "no_due_comments")
            sync.assert_called_once()

    def test_report_does_not_rearm_repeated_empty_reply_with_unchanged_count(self):
        task=("comments","douyin",1)
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'mine',0,1,'partial')")
            db.execute("INSERT INTO comment_read_retry VALUES('douyin',1,'work','mine','empty_reply',3,?,'mine',2)",(NOW-86400,))
        with patch.object(collect.time,"time",return_value=NOW),patch.object(
                self.inbox,"sync",return_value={"state":"collected"}) as sync:
            self.assertEqual(collect._run_job(self.wb,task,NOW),"no_due_comments")
            with closing(self.inbox.connect()) as db,db:
                db.execute("UPDATE comment_read_retry SET level=1 WHERE identity='mine'")
            self.assertEqual(collect._run_job(self.wb,task,NOW),"no_due_comments")
            sync.assert_not_called()
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("UPDATE accountwork SET comment_count=3 WHERE id=10")
            self.assertEqual(collect._run_job(self.wb,task,NOW),"collected")
            sync.assert_called_once_with(self.wb,10,origin="report")

    def test_local_exact_notice_closes_gap_without_network(self):
        with closing(self.inbox.connect()) as db,db:
            db.executescript("""
                CREATE TABLE interaction_event(platform,account_id,note_id,comment_id,event_time,
                    event_id,handled_at,category,title,body);
                INSERT INTO interaction_event VALUES
                  ('douyin',1,'mine','b',104,1,NULL,'mentions','评论','local'),
                  ('douyin',1,'mine','a',101,2,NULL,'mentions','评论','local');
            """)
        with patch.object(collect.time,"time",return_value=NOW),patch.object(
                self.inbox,"sync",return_value={"state":"collected"}) as sync:
            task=("comments","douyin",1)
            self.assertEqual(collect._run_job(self.wb,task,NOW),"no_due_comments")
            sync.assert_not_called()
            with closing(self.inbox.connect()) as db,db:
                db.execute("UPDATE interaction_event SET account_id=2 WHERE comment_id='b'")
            self.assertEqual(collect._run_job(self.wb,task,NOW),"collected")
            sync.assert_called_once_with(self.wb,10,origin="report")

    def test_risk_identity_and_recent_native_dispatch_prevent_new_reads(self):
        with patch.object(collect.time, "time", return_value=NOW), patch.object(self.inbox, "sync") as comments:
            self.sync.cooldowns.return_value = {1: {"platform": "douyin", "manual": True}}
            self.assertEqual(collect._run_job(self.wb, ("works", "douyin", 1), NOW), "deferred")
            self.assertEqual(collect._run_job(self.wb, ("comments", "douyin", 1), NOW), "deferred")
            self.sync.cooldowns.return_value = {}
            with closing(sqlite3.connect(self.source)) as db, db:
                db.execute("INSERT INTO riskevent VALUES('direct','risk',datetime(?,'unixepoch'))", (NOW-2,))
            self.assertEqual(collect._run_job(self.wb, ("comments", "douyin", 1), NOW), "deferred")
            self.assertEqual(collect._run_job(self.wb, ("works", "xhs", 1), NOW), "unavailable")
            with closing(self.inbox.connect()) as db, db:
                db.execute("INSERT INTO account_sync_run VALUES('douyin',1,?,'completed')", (NOW-10,))
            self.assertEqual(collect._run_job(self.wb, ("works", "douyin", 1), NOW), "already_requested")
            comments.assert_not_called()
            self.sync.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
