"""Mixed local interaction and own-work processing, without platform calls."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import Request

from mediahub.interaction_probe import save_observation
from mediahub.web import Workbench, create_server
from test_interaction_douyin_entry import seed
from test_unified_gateway import OPENER, running


class UnifiedBatchTest(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source=root/"source.db"
        now=int(time.time())
        seed(self.source,now)
        self.wb=Workbench(self.source,root/"data"/"metrics.db",0)
        for handler in self.wb.logger.handlers[:]:
            self.addCleanup(handler.close)
            self.addCleanup(self.wb.logger.removeHandler,handler)
        self.probe=self.wb.interaction_probe
        self.probe.configure(True)
        self.like={"platform":"douyin","account_id":1,"event_id":"like"}
        self.comment={"platform":"douyin","account_id":1,"work_id":1,"item_id":"one","comment_id":"a"}
        save_observation(self.probe.path,"douyin",1,"notifications",200,"notice_list",2,[
            ("like","likes",now,"访客","赞","","one","作品甲",""),
            ("same","mentions",now,"访客","评论","客户留言","one","作品甲","a")])

    def states(self):
        with closing(sqlite3.connect(self.probe.path)) as db:
            return (set(r[0] for r in db.execute("SELECT event_id FROM interaction_event WHERE handled_at IS NOT NULL")),
                    set(db.execute("SELECT platform,account_id,item_id,comment_id FROM comment_inbox_handled")))

    def test_http_mixed_mark_and_undo_share_exact_comment_only(self):
        base=self.enterContext(running(create_server(self.wb,0)))
        def post(handled):
            data={"events":[self.like,self.comment,self.comment],"handled":handled}
            request=Request(base+"/api/interaction-inbox/mark-batch",data=json.dumps(data).encode(),
                            headers={"Origin":base,"Content-Type":"application/json"})
            with OPENER.open(request,timeout=5) as r:
                return json.load(r)
        with patch("mediahub.catalog.call") as upstream:
            self.assertEqual(post(True),{"handled":True,"selected":2,"changed":2})
            self.assertEqual(self.states(),({"same","like"},{("douyin",1,"one","a")}))
            self.assertEqual(post(True)["changed"],0)
            self.assertEqual(post(False)["changed"],2)
            self.assertEqual(self.states(),(set(),set()))
            upstream.assert_not_called()

    def test_reject_wrong_scope_deleted_or_invalid_selection_atomically(self):
        self.wb.comment_inbox.review_deleted(self.source,1,"a",True)
        for wrong in (self.comment,dict(self.like,event_id="same"),dict(self.comment,event_id="like"),
                      dict(self.comment,account_id=2),dict(self.comment,work_id=2,item_id="two"),
                      dict(self.comment,comment_id="watch"),dict(self.comment,account_id=True),
                      dict(self.comment,account_id=3,work_id=3,item_id="three",comment_id="b"),
                      dict(self.comment,work_id=6,item_id="dup",comment_id="c")):
            with self.subTest(wrong=wrong),self.assertRaises(ValueError):
                self.probe.mark_batch(self.source,[self.like,wrong],True)
            self.assertEqual(self.states(),(set(),set()))

    def test_full_page_across_four_platforms(self):
        events=[self.like,self.comment,dict(self.comment,platform="xhs",account_id=4,work_id=4)]
        with closing(sqlite3.connect(self.source)) as db,db:
            for account,platform in ((7,"shipinhao"),(8,"kuaishou")):
                db.execute("INSERT INTO douyinaccount VALUES(?,?,'','','active','','',0,1)",(account,platform))
                db.execute("INSERT INTO accountwork VALUES(?,?,?,'one','作品',1,1)",(account,platform,account))
                for n in range(49 if account==7 else 48):
                    db.execute("INSERT INTO commentrecord VALUES(NULL,?,0,'one',?,'正文','作者',10,'')",
                               (platform,str(n+1)))
                    events.append(dict(self.comment,platform=platform,account_id=account,work_id=account,comment_id=str(n+1)))
        self.assertEqual(self.probe.mark_batch(self.source,events,True)["changed"],100)
        self.assertEqual(len(self.states()[1]),99)
        self.assertEqual(self.probe.mark_batch(self.source,events,False)["changed"],100)
        self.assertEqual(self.states(),(set(),set()))

    def test_rollback_on_second_write(self):
        with closing(sqlite3.connect(self.probe.path)) as db,db:
            db.execute("""CREATE TRIGGER reject_change BEFORE INSERT ON comment_inbox_handled
                BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.probe.mark_batch(self.source,[self.like,self.comment],True)
        self.assertEqual(self.states(),(set(),set()))
