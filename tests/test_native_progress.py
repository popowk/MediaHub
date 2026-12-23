import json
import threading
import unittest
from unittest.mock import Mock,patch
from mediahub.native_progress import NativeProgress

def dm(status="running",started="2026-12-15T03:40:00.000Z"):
    return {"task_key":"dm_sync:5","category":"dm_sync","platform":"shipinhao",
            "account_id":5,"status":status,"started_at":started,"elapsed_seconds":2,
            "title":"private title","error":"private error",
            "extra":{"result":{"fetched":4,"messages":23,"source":"browser","text":"private text"}}}

class NativeProgressTest(unittest.TestCase):
    def details(self,logger):
        return [json.loads(c.args[1]) for c in logger.info.call_args_list if c.args[0]=="detail %s"]

    def test_transitions_and_counts(self):
        observer=NativeProgress()
        log=Mock()
        observer.observe(log,[dm("completed")])
        self.assertEqual(self.details(log),[])
        started="2026-12-15T03:41:00.000Z"
        for status in ("running","running","completed","completed"):
            observer.observe(log,[dm(status,started)])
        rows=self.details(log)
        self.assertEqual([(r["stage"],r["state"]) for r in rows],[("dispatch","running"),("finished","completed")])
        self.assertEqual((rows[-1]["account_id"],rows[-1]["fetched"],rows[-1]["messages"]),(5,4,23))
        self.assertNotIn("private",json.dumps(rows))

    def test_comment_scope_and_fast_terminal(self):
        observer=NativeProgress()
        log=Mock()
        observer.observe(log,[])
        comment={**dm("skipped"),"task_key":"work_comments_sync:123","category":"works_sync",
                 "extra":{"kind":"work_comments","work_id":123,"result":{"fetched":0}}}
        observer.observe(log,[comment,{**comment,"task_key":"works_sync:5"},
                              {**comment,"extra":{"kind":"work_comments","work_id":456}},
                              {**dm(),"account_id":8}])
        rows=self.details(log)
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0]["task"],rows[0]["work_id"],rows[0]["state"]),("comment_collect",123,"skipped"))

    def test_shared_snapshot_preserves_dm_and_comment_observers(self):
        from mediahub.account_sync import tasks
        observer=NativeProgress()
        wb=Mock(upstream_port=8000)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        work={"category":"works_sync","task_key":"works_sync:1","status":"running"}
        comment={**dm(),"task_key":"work_comments_sync:77","category":"works_sync",
                 "extra":{"kind":"work_comments","work_id":77}}
        with patch("mediahub.native_progress.catalog.call",return_value={"tasks":[dm(),work,comment]}) as call:
            progress=tasks(8000,on_snapshot=lambda rows:observer.tick(wb,100,rows=rows))
            observer.tick(wb,100)
            call.assert_called_once()
            self.assertIn("works_sync:1",progress)
            events=self.details(wb.logger)
            self.assertEqual([row["task"] for row in events],["dm_collect","comment_collect"])

    def test_bounded_read_only_poll(self):
        observer=NativeProgress()
        wb=Mock(upstream_port=8000)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        with patch("mediahub.native_progress.catalog.call",return_value={"tasks":[]}) as call:
            observer.tick(wb,100)
            observer.tick(wb,129)
            call.assert_called_once_with(8000,"/api/progress/tasks",method="GET",timeout=3)
            observer.tick(wb,130)
            self.assertEqual(call.call_count,2)
            wb.stop_event.set()
            observer.tick(wb,160)
            self.assertEqual(call.call_count,2)
