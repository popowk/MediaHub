import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from mediahub.interaction_probe import InteractionProbe, save_observation, xhs_events


class InteractionRetentionTest(unittest.TestCase):
    def test_revision_changes_only_for_new_or_enriched_events(self):
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            logger=Mock()
            row={"id":"n1","time":now-5,"title":"评论",
                 "commentInfo":{"content":"测试"}}
            first=xhs_events("mentions",{"messageList":[row]},now)
            self.assertTrue(first)
            self.assertTrue(save_observation(path,"xhs",5,"mentions",200,"messageList",1,first))
            self.assertTrue(probe.tick(logger))
            self.assertTrue(save_observation(path,"xhs",5,"mentions",200,"messageList",1,first))
            probe.next_tick=0
            self.assertFalse(probe.tick(logger))
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("UPDATE interaction_event SET comment_id='verified' WHERE event_id='n1'")
            probe.next_tick=0
            self.assertTrue(probe.tick(logger))
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("UPDATE interaction_event SET handled_at=? WHERE event_id='n1'",(now,))
            probe.next_tick=0
            self.assertFalse(probe.tick(logger))

    def test_idle_cleanup_expires_rows_even_without_new_ingestion(self):
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            with closing(sqlite3.connect(path)) as db,db:
                db.executemany("""INSERT INTO interaction_event
                    (platform,account_id,event_id,category,event_time,actor,title,body,note_id,note_title)
                    VALUES('xhs',5,?,'likes',?,'','','','','')""",
                    [("old",now-31*86400),("fresh",now-60)])
                db.execute("INSERT INTO interaction_unread VALUES('xhs',5,'likes',3,?)",(now-2*86400,))
                db.execute("INSERT INTO interaction_probe VALUES('xhs',5,'likes',200,'messageList',1,?)",(now-8*86400,))
            probe.tick(Mock())
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT event_id FROM interaction_event").fetchall(),[("fresh",)])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_unread").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_probe").fetchone()[0],0)
            self.assertGreater(probe.next_maintenance,time.monotonic())
