import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from mediahub.account_sync import AccountSync

class AccountSyncTest(unittest.TestCase):
    def test_due_work_rotates_around_notice_read_then_resumes_without_replanning(self):
        from mediahub.account_sync import NOTICE_GAP
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=Path(tmp)/"db",upstream_port=8000,logger=Mock(),
                               stop_event=threading.Event(),upstream_status=Mock())
            wb.upstream_status.status.return_value={"ready":True}
            accounts=[{"id":k,"platform":"xhs","status":"active"} for k in (5,6)]
            with closing(service.connect()) as db,db:
                db.executemany("INSERT INTO account_sync_plan VALUES(?,'xhs',1,1,?)",[(5,990),(6,995)])
            with patch("mediahub.account_sync.time.monotonic",return_value=100) as clock,patch(
                    "mediahub.account_sync.catalog.accounts",return_value=accounts),patch(
                    "mediahub.account_sync.tasks",return_value={}),patch.object(service,"submit") as send:
                self.assertTrue(service.begin_notification_read(5))
                service.tick(wb,1000)
                self.assertEqual(send.call_args.args[1],6)
                service.end_notification_read(5,read=True)
                clock.return_value+=NOTICE_GAP
                service.tick(wb,1000+NOTICE_GAP)
                self.assertEqual(send.call_args.args[1],5)
                with closing(service.connect()) as db,db:
                    db.execute("""INSERT INTO account_sync_run(account_id,platform,trigger,started,status)
                        VALUES(5,'xhs','auto',1000,'running')""")
                self.assertFalse(service.begin_notification_read(5))

    def test_channels_next_hourly_check_follows_appointment_without_repeating(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"up.sqlite"
            svc=AccountSync(Path(tmp)/"notify.sqlite",source=source)
            now=1800000000
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE accountwork(platform,account_id,create_time,status)")
                db.executemany("INSERT INTO accountwork VALUES('shipinhao',?,?,?)",
                    [(1,now+100,"published"),(1,now-800,"scheduled"),(2,now+50,"scheduled"),
                     (1,now+900,"scheduled"),(1,now+900,"scheduled")])
            for enabled,hours,due,expected in [(1,1,3600,990),(1,1,150,150),(0,1,3600,3600),(1,3,10800,10800)]:
                with closing(svc.connect()) as db,db:
                    db.execute("INSERT OR REPLACE INTO account_sync_plan VALUES(1,'shipinhao',?,?,?)",
                               (hours,enabled,now+due))
                svc._align_channels_check(1,now)
                with closing(svc.connect()) as db,db:
                    self.assertEqual(db.execute("SELECT due FROM account_sync_plan").fetchone()[0],now+expected)
                    db.execute("UPDATE account_sync_plan SET due=?", (now+7200,))
                svc._align_channels_check(1,now+990)
                with closing(svc.connect()) as db:
                    self.assertEqual(db.execute("SELECT due FROM account_sync_plan").fetchone()[0],now+7200)

    def test_channels_change_of_id_gets_one_short_follow_up_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"up.sqlite"
            svc=AccountSync(Path(tmp)/"notify.sqlite",source=source)
            stamp=1704067200
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("""CREATE TABLE accountwork(platform,account_id,item_id,desc,cover_url,
                    create_time,status,fetched_at,play_count,comment_count,like_count,share_count,collect_count)""")
                for item,ts,state,seen in [("old",stamp,"scheduled","2023-12-31"),
                                           ("new",0,"publication_unknown","2024-01-01")]:
                    db.execute("""INSERT INTO accountwork VALUES('shipinhao',1,?,'title',?,?,?,?,0,0,0,0,0)""",
                               ("export/"+item,"https://finder.video.qq.com/?encfilekey=unique-cover-key-001",ts,state,seen))
            for elapsed,expected in [(105,405),(405,3600)]:
                with closing(svc.connect()) as db,db:
                    db.execute("INSERT OR REPLACE INTO account_sync_plan VALUES(1,'shipinhao',1,1,?)",(stamp+3600,))
                svc._align_channels_check(1,stamp+elapsed)
                with closing(svc.connect()) as db:
                    self.assertEqual(db.execute("SELECT due FROM account_sync_plan").fetchone()[0],stamp+expected)

    def test_work_commit_hint_only_advances_one_local_status_check(self):
        for changed in (False,True):
            with self.subTest(changed=changed),tempfile.TemporaryDirectory() as tmp:
                source=Path(tmp)/"source.db"
                wal=Path(str(source)+"-wal")
                wal.write_bytes(b"start")
                service=AccountSync(Path(tmp)/"state.db",source=source)
                wb=SimpleNamespace(upstream_port=8000,logger=Mock(),refresh=Mock(),stop_event=threading.Event())
                service._following=(1,"works_sync:3",180)
                checks=[]
                def progress(port,timeout):
                    checks.append(round(clock.return_value-100,2))
                    # A write by another account cannot complete our task.
                    if len(checks)==1:
                        return {"works_sync:4":{"status":"completed"}}
                    return {"works_sync:3":{"status":"completed"}}
                def wait(seconds):
                    clock.return_value+=seconds
                    if changed:
                        with wal.open("ab") as file:
                            file.write(b"x")
                    return False
                def finish(*args,**kwargs):
                    service._following=None
                with patch("mediahub.account_sync.time.monotonic",return_value=100) as clock, \
                     patch.object(service.progress_wake,"wait",side_effect=wait), \
                     patch("mediahub.account_sync.tasks",side_effect=progress), \
                     patch.object(service,"reconcile",side_effect=finish) as reconcile:
                    service.wait_for_progress(wb,12)
                self.assertEqual(checks,[.6,4.6] if changed else [4,8])
                reconcile.assert_called_once()
                self.assertEqual(clock.return_value,112)

    def test_recovered_account_waits_without_spending_hourly_plan_or_blocking_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            with closing(sqlite3.connect(source)) as db,db:
                db.executescript("""
                    CREATE TABLE douyinaccount(id,platform,status);
                    INSERT INTO douyinaccount VALUES(2,'douyin','active'),(6,'douyin','active');
                    CREATE TABLE accountriskstate(account_id,risk_level,last_recovery_at,operation_not_before,
                        session_rest_until,cooldown_until,manual_review_required,last_risk_reason);
                    INSERT INTO accountriskstate VALUES(2,0,'1970-01-01 00:16:40.713',NULL,NULL,NULL,0,NULL);
                """)
            svc=AccountSync(Path(tmp)/"state.db",source=source,port=8000)
            wb=SimpleNamespace(source=source,upstream_port=8000,logger=Mock(),upstream_status=Mock(),
                               stop_event=threading.Event())
            wb.upstream_status.status.return_value={"ready":True}
            accounts=[{"id":k,"platform":"douyin","status":"active"} for k in (2,6)]
            with closing(svc.connect()) as db,db:
                db.executemany("INSERT INTO account_sync_plan VALUES(?,'douyin',1,1,?)",[(2,990),(6,995)])
            with patch("mediahub.account_sync.catalog.accounts",return_value=accounts),patch(
                    "mediahub.account_sync.tasks",return_value={}),patch("mediahub.account_sync.catalog.sync_account") as read:
                self.assertEqual(svc.submit(wb,2,"report",1012)["status"],"busy")
                self.assertEqual(svc.submit(wb,2,"auto",1045)["status"],"busy")
                self.assertEqual(svc.public()["cooldowns"],{})
                self.assertEqual(svc.public()["plans"][0]["due"],990)
                with patch.object(svc,"submit") as send:
                    svc.tick(wb,1012)
                    self.assertEqual(send.call_args.args[1],6)
                with closing(sqlite3.connect(source)) as db,db:
                    db.execute("""UPDATE accountriskstate SET operation_not_before='1970-01-01 00:17:30',
                                  session_rest_until='1970-01-01 00:17:40'""")
                for stamp in (1046,1051):
                    self.assertEqual(svc.submit(wb,2,"auto",stamp)["status"],"busy")
                read.assert_not_called()
                svc.tick(wb,1060)
                read.assert_called_once_with(source,8000,2)

    def test_only_exact_local_pacing_rechecks_once_and_keeps_reconfigured_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc=AccountSync(Path(tmp)/"state.db")
            def skip(start,error,due=None):
                with closing(svc.connect()) as db,db:
                    db.execute("INSERT OR REPLACE INTO account_sync_plan VALUES(2,'douyin',1,1,?)",
                               (due or start+3600,))
                    db.execute("""INSERT INTO account_sync_run(account_id,platform,trigger,started,status)
                                VALUES(2,'douyin','auto',?,'running')""",(start,))
                svc.reconcile({"works_sync:2":{"started_at":str(start),"status":"skipped","error":error}},
                              start+3,Mock())
                return svc.public()["plans"][0]["due"]
            self.assertEqual(skip(1000,"尚未达到该操作最小间隔"),1093)
            self.assertEqual(skip(1093,"账号操作节奏等待中"),4693)
            for error,due in (("账号操作节奏等待中",9050),("账号操作节奏等待中 private",None),("平台风险冷却",None)):
                with closing(svc.connect()) as db,db:
                    db.execute("DELETE FROM account_sync_run")
                self.assertEqual(skip(5000,error,due),due or 8600)
                self.assertNotIn("private",str(svc.public()))

    def test_shared_cooldown_defers_only_due_plans_and_rechecks_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            with closing(sqlite3.connect(source)) as db,db:
                db.executescript("""
                    CREATE TABLE douyinaccount(id,platform,status);
                    INSERT INTO douyinaccount VALUES(3,'kuaishou','active');
                    CREATE TABLE accountriskstate(account_id,cooldown_until,last_risk_reason,manual_review_required);
                    INSERT INTO accountriskstate VALUES(3,'1970-01-01 04:00:00.123','共享网络出口私有信息已触发出口组熔断',0);
                """)
            service=AccountSync(Path(tmp)/"state.db",source=source,port=8000)
            wb=SimpleNamespace(source=source,upstream_port=8000,logger=Mock(),upstream_status=Mock(),
                               stop_event=threading.Event(),refresh=Mock())
            wb.upstream_status.status.return_value={"ready":True}
            acc={"id":3,"platform":"kuaishou","status":"active"}
            policy={"risk_control":{"enabled":True,"cooldown_enabled":True}}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[acc]),patch(
                    "mediahub.account_sync.catalog.sync_account") as send,patch(
                    "mediahub.account_sync.tasks",return_value={}),patch(
                    "mediahub.account_sync.catalog.call",return_value=policy),patch(
                    "mediahub.account_sync.time.time",return_value=13000):
                service.configure(source,3,1,True,now=10000)
                hold=service.submit(wb,3,now=13000)
                self.assertFalse(hold["accepted"])
                self.assertIn("12:00:01",hold["message"])
                data=service.public()
                self.assertTrue(data["cooldowns"][3]["shared"])
                self.assertNotIn("私有信息",str(data))
                self.assertEqual(data["plans"][0]["due"],13600)
                service.tick(wb,13600)
                self.assertEqual(service.public()["plans"][0]["due"],13600)
                self.assertFalse(service.public()["runs"])
                with closing(sqlite3.connect(source)) as db,db:
                    db.execute("UPDATE accountriskstate SET cooldown_until='1970-01-01 04:01:00'")
                service.tick(wb,14401)
                send.assert_not_called()
                with closing(sqlite3.connect(source)) as db,db:
                    db.execute("UPDATE accountriskstate SET cooldown_until=NULL,manual_review_required=1")
                service.tick(wb,14402)
                send.assert_not_called()
                self.assertTrue(service.public()["cooldowns"][3]["manual"])
                with closing(sqlite3.connect(source)) as db,db:
                    db.execute("UPDATE accountriskstate SET manual_review_required=0")
                    db.execute("ALTER TABLE accountriskstate ADD COLUMN risk_level INTEGER DEFAULT 1")
                service.tick(wb,14402)
                self.assertTrue(service.public()["cooldowns"][3]["recovering"])
                self.assertFalse(service.submit(wb,3,now=14402)["accepted"])
                self.assertEqual(service.public()["plans"][0]["due"],13600)
                send.assert_not_called()
                with closing(sqlite3.connect(source)) as db,db:
                    db.execute("UPDATE accountriskstate SET risk_level=0")
                service.tick(wb,14403)
                send.assert_called_once()
                self.assertEqual(service.public()["runs"][0]["status"],"running")

    def test_schedule_and_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            service=AccountSync(path)
            wb=SimpleNamespace(source=Path(tmp)/"source.db",upstream_port=8000,
                upstream_status=Mock(),logger=Mock(),
                stop_event=threading.Event(),refresh=Mock())
            wb.upstream_status.status.return_value={"ready":True}
            account={"id":1,"platform":"douyin","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch(
                "mediahub.account_sync.catalog.sync_account",return_value={"accepted":True}) as send,patch(
                "mediahub.account_sync.tasks",return_value={}) as progress:
                service.configure(wb.source,1,1,True,now=10000)
                service.tick(wb,13599)
                send.assert_not_called()
                service.tick(wb,13600)
                send.assert_called_once()
                self.assertEqual(service.public()["runs"][0]["status"],"running")
                self.assertFalse(service.submit(wb,1,now=13601)["accepted"])
                progress.return_value={"works_sync:1":{"started_at":"new","status":"completed","extra":{"result":{"fetched":10,"added":2}}}}
                service.tick(wb,13630)
                wb.refresh.assert_called_once()
                self.assertEqual(service.public()["runs"][0]["status"],"completed")
                details=[json.loads(call.args[1]) for call in wb.logger.info.call_args_list
                         if call.args and call.args[0]=="detail %s"]
                self.assertTrue(any(d.get("task")=="work_sync" and d.get("stage")=="dispatch" for d in details))
                self.assertTrue(any(d.get("task")=="work_sync" and d.get("state")=="submitted" for d in details))
                terminal=next(d for d in details if d.get("task")=="work_sync" and d.get("state")=="completed")
                self.assertEqual((terminal["fetched"],terminal["added"]),(10,2))
                self.assertIn("elapsed_ms",terminal)
                self.assertIn("读取 10 条",service.public()["runs"][0]["detail"])
                service.tick(wb,13631)
                send.assert_called_once()
                self.assertEqual(AccountSync(path).public()["plans"][0]["due"],17200)
                account["status"]="invalid"
                service.tick(wb,17200)
                self.assertEqual(service.public()["plans"][0]["enabled"],1)
                self.assertEqual(service.public()["plans"][0]["due"],20800)
                self.assertEqual(service.public()["runs"][0]["status"],"skipped")
                account["status"]="active"
                service.tick(wb,20800)
                self.assertEqual(send.call_count,2)

    def test_manual_submit_wakes_idle_loop_and_reads_only_local_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),
                               stop_event=threading.Event(),refresh=Mock(return_value={"status":"ok"}))
            account={"id":3,"platform":"kuaishou","status":"active"}
            def progress(status):
                return {"tasks":[{"category":"works_sync","task_key":"works_sync:3","started_at":"new",
                     "account_id":3,"platform":"kuaishou","status":status,"extra":{"result":{"fetched":29,"added":0}}}]}
            waits=[]
            with patch("mediahub.account_sync.time.monotonic",return_value=100) as clock, \
                 patch("mediahub.account_sync.catalog.accounts",return_value=[account]), \
                 patch("mediahub.account_sync.catalog.sync_account") as send, \
                 patch("mediahub.account_sync.catalog.call",side_effect=[progress("running"),progress("completed")]) as call:
                def wait(seconds):
                    waits.append(seconds)
                    if len(waits)==1:
                        clock.return_value+=1
                        self.assertTrue(service.submit(wb,3,progress={})["accepted"])
                        return service.progress_wake.is_set()
                    clock.return_value+=seconds
                    return False
                with patch.object(service.progress_wake,"wait",side_effect=wait):
                    service.wait_for_progress(wb,30)
                    service.wait_for_progress(wb,30)
                self.assertEqual(waits,[30,4,4,21,30])
                send.assert_called_once()
                self.assertEqual(call.call_count,2)
                for req in call.call_args_list:
                    self.assertEqual(req.args,(8000,"/api/progress/tasks"))
                    self.assertEqual(req.kwargs,{"method":"GET","timeout":2})
                wb.refresh.assert_called_once()
                self.assertEqual(service.public()["runs"][0]["status"],"completed")

    def test_busy_snapshot_retries_only_local_refresh_after_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),
                               stop_event=threading.Event(),refresh=Mock(side_effect=[{"status":"busy"},{"status":"ok"}]))
            task={"category":"works_sync","task_key":"works_sync:1","status":"completed","started_at":"new"}
            with patch("mediahub.account_sync.time.monotonic",return_value=0) as clock, \
                 patch("mediahub.account_sync.catalog.accounts",return_value=[{"id":1,"platform":"douyin","status":"active"}]), \
                 patch("mediahub.account_sync.catalog.sync_account") as send, \
                 patch("mediahub.account_sync.catalog.call",return_value={"tasks":[task]}) as call:
                def wait(seconds):
                    clock.return_value+=seconds
                    return False
                with patch.object(service.progress_wake,"wait",side_effect=wait):
                    run=service.submit(wb,1,progress={})["run_id"]
                    service.wait_for_progress(wb,30)
                    service.wait_for_progress(wb,30)
                send.assert_called_once()
                call.assert_called_once()
                self.assertEqual(wb.refresh.call_count,2)
                saved=[json.loads(entry.args[1]) for entry in wb.logger.info.call_args_list
                       if entry.args[0]=="detail %s"]
                self.assertEqual([row["task_id"] for row in saved if row["stage"]=="snapshot_ready"],[run])

    def test_progress_timeout_returns_to_regular_schedule_without_resubmission(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),
                               stop_event=threading.Event(),refresh=Mock())
            account={"id":1,"platform":"douyin","status":"active"}
            with patch("mediahub.account_sync.time.monotonic",return_value=10) as clock, \
                 patch("mediahub.account_sync.catalog.accounts",return_value=[account]), \
                 patch("mediahub.account_sync.catalog.sync_account") as send, \
                 patch("mediahub.account_sync.catalog.call",side_effect=TimeoutError()) as call:
                def wait(seconds):
                    clock.return_value+=seconds
                    return False
                with patch.object(service.progress_wake,"wait",side_effect=wait):
                    service.submit(wb,1,progress={})
                    service.wait_for_progress(wb,30)
                    service.wait_for_progress(wb,30)
                    wb.stop_event.set()
                    service.wait_for_progress(wb,30)
                self.assertEqual(clock.return_value,70)
                call.assert_called_once()
                send.assert_called_once()
                self.assertEqual(service.public()["runs"][0]["status"],"running")
                wb.refresh.assert_not_called()
                service.reconcile({"works_sync:1":{"status":"completed","started_at":"new"}},
                                  2000000000,wb.logger,refresh=wb.refresh)
                wb.refresh.assert_called_once()

    def test_terminal_timing_and_visible_ui_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),
                               refresh=Mock(return_value={"status":"ok"}))
            with patch("mediahub.account_sync.catalog.accounts",return_value=[{"id":1,"platform":"douyin","status":"active"}]),patch("mediahub.account_sync.catalog.sync_account"):
                run=service.submit(wb,1,progress={})["run_id"]
            self.assertFalse(service.mark_rendered(run,wb.logger))
            task={"status":"completed","started_at":"new","finished_at":"2026-12-22T09:51:29.123Z",
                  "extra":{"result":{"reader_result_ms":1797933088001,"source_db_committed_ms":1797933089090,
                                     "first_verified_page_ms":1797933070000}}}
            self.assertTrue(service.reconcile({"works_sync:1":task},2000000000,wb.logger,refresh=wb.refresh))
            self.assertTrue(service.mark_rendered(run,wb.logger))
            self.assertFalse(service.mark_rendered(run,wb.logger))
            rows=[json.loads(call.args[1]) for call in wb.logger.info.call_args_list if call.args[0]=="detail %s"]
            self.assertTrue(all(r["task_id"]==run for r in rows))
            terminal=next(r for r in rows if r.get("state")=="completed")
            self.assertEqual(terminal["upstream_finished_ms"],1797933089123)
            self.assertEqual(terminal["reader_result_ms"],1797933088001)
            self.assertEqual(terminal["source_db_committed_ms"],1797933089090)
            self.assertNotIn("first_verified_page_ms",terminal)
            times=[rows[0]["dispatched_ms"],terminal["result_observed_ms"],terminal["history_committed_ms"],
                   rows[-2]["snapshot_ready_ms"],rows[-1]["ui_ack_ms"]]
            self.assertEqual(times,sorted(times))
            self.assertEqual(service.public()["runs"][0]["ui_ack_ms"],times[-1])

    def test_failed_later_page_reports_only_observed_source_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock())
            account={"id":3,"platform":"kuaishou","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch("mediahub.account_sync.catalog.sync_account"):
                run=service.submit(wb,3,progress={})["run_id"]
            task={"started_at":"new","status":"failed","error":"ks_feed_server",
                  "extra":{"result":{"first_verified_page_ms":1797933087000,"fetched":20}}}
            self.assertFalse(service.reconcile({"works_sync:3":task},2000000000,wb.logger))
            info=json.loads(wb.logger.info.call_args.args[1])
            self.assertEqual((info["task_id"],info["first_verified_page_ms"]),(run,1797933087000))
            self.assertFalse({"fetched","source_db_committed_ms","reader_result_ms","upstream_finished_ms"} & info.keys())

    def test_ui_ack_migrates_existing_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("""CREATE TABLE account_sync_run(id INTEGER PRIMARY KEY,account_id INTEGER,
                    platform TEXT,trigger TEXT,started REAL,status TEXT,previous_start TEXT,detail TEXT,finished REAL)""")
                db.execute("INSERT INTO account_sync_run VALUES (8,1,'xhs','manual',1,'completed','','old',2)")
            service=AccountSync(path)
            row=service.public()["runs"][0]
            self.assertEqual((row["id"],row["detail"],row["ui_ack_ms"]),(8,"old",None))
            self.assertTrue(service.mark_rendered(8,Mock()))
            self.assertFalse(AccountSync(path).mark_rendered(8,Mock()))

    def test_idle_scheduler_uses_one_connection_and_no_upstream_task_read(self):
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            account={"id":1,"platform":"douyin","status":"active"}
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),
                stop_event=threading.Event(),refresh=Mock())
            wb.upstream_status.status.return_value={"ready":True}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]):
                service.configure(None,1,6,False,now=100)
                with patch.object(service,"connect",wraps=service.connect) as connect,patch("mediahub.account_sync.tasks") as tasks:
                    service.tick(wb,200)
                    connect.assert_called_once()
                    tasks.assert_not_called()
            with closing(service.connect()) as db:
                indexes={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertTrue({"account_sync_plan_due","account_sync_run_pending",
                                 "account_sync_run_uncertain"} <= indexes)
                self.assertEqual(db.execute("SELECT enabled,hours FROM account_sync_plan").fetchone()[:],(0,6))

    def test_default_plan_lookup_batches_current_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            accounts=[{"id":i,"platform":"xhs","status":"active"} for i in range(1,1002)]
            service.ensure_defaults(accounts,100)
            service.ensure_defaults(accounts,200)
            self.assertEqual(len(service.public()["plans"]),1001)
            self.assertTrue(all(p["due"]==100 for p in service.public()["plans"]))

    def test_busy_upstream_prevents_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock())
            with patch("mediahub.account_sync.catalog.accounts",return_value=[{"id":1,"platform":"douyin","status":"active"}]),patch(
                "mediahub.account_sync.catalog.sync_account") as send:
                result=service.submit(wb,1,progress={"works_sync:2":{"status":"running"}})
                self.assertFalse(result["accepted"])
                send.assert_not_called()
                self.assertFalse(service.public()["runs"])

    def test_default_plans_preserve_explicit_off_and_intervals(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            accounts=[{"id":i,"platform":"douyin","status":"active"} for i in (1,2,3)]
            accounts.append({"id":4,"platform":"xhs","status":"invalid"})
            with patch("mediahub.account_sync.catalog.accounts",return_value=accounts):
                service.configure(None,1,6,False,now=100)
                service.configure(None,2,12,True,now=100)
                service.ensure_defaults(accounts,200)
                plans={p["account_id"]:p for p in service.public()["plans"]}
                self.assertEqual((plans[1]["enabled"],plans[1]["hours"]),(0,6))
                self.assertEqual((plans[2]["enabled"],plans[2]["hours"]),(1,12))
                self.assertEqual((plans[3]["enabled"],plans[3]["hours"],plans[3]["due"]),(1,1,200))
                self.assertNotIn(4,plans)

    def test_waiting_user_and_blocked_tasks_stay_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),
                logger=Mock(),refresh=Mock())
            account={"id":1,"platform":"douyin","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch(
                "mediahub.account_sync.catalog.sync_account",return_value={"accepted":True}) as send:
                self.assertTrue(service.submit(wb,1,now=10000,progress={})["accepted"])
                for status in ("waiting_user","blocked"):
                    progress={"works_sync:1":{"started_at":"new","status":status}}
                    self.assertFalse(service.reconcile(progress,14000))
                    self.assertEqual(service.public()["runs"][0]["status"],"running")
                    self.assertFalse(service.submit(wb,1,now=14000,progress=progress)["accepted"])
                send.assert_called_once()
                # A malformed optional result must not prevent a real terminal state.
                progress={"works_sync:1":{"started_at":"new","status":"completed","extra":["unexpected"]}}
                self.assertTrue(service.reconcile(progress,14001))
                self.assertEqual(service.public()["runs"][0]["status"],"completed")

    def test_manual_submission_refreshes_previously_completed_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),
                logger=Mock(),refresh=Mock())
            accounts=[{"id":i,"platform":"douyin","status":"active"} for i in (1,2)]
            with patch("mediahub.account_sync.catalog.accounts",return_value=accounts),patch(
                "mediahub.account_sync.catalog.sync_account",return_value={"accepted":True}) as send:
                self.assertTrue(service.submit(wb,1,now=10000,progress={})["accepted"])
                progress={"works_sync:1":{"started_at":"new","status":"completed","extra":None}}
                self.assertTrue(service.submit(wb,2,now=10030,progress=progress)["accepted"])
                wb.refresh.assert_called_once()
                self.assertEqual(send.call_count,2)
                self.assertEqual([r["status"] for r in service.public()["runs"]],["running","completed"])

    def test_failure_reason_classification_does_not_expose_raw_data(self):
        from mediahub.account_sync import failure_reason,ks_business_code
        self.assertEqual(ks_business_code({"error":"未抓到作品:ks_rest_business:code=2(详情)"}),2)
        self.assertIsNone(ks_business_code({"error":"ks_rest_business:code=12345678"}))
        self.assertIsNone(ks_business_code({"error":"ks_rest_business:code=321secret"}))
        reason=failure_reason({"error":"未抓到作品:logged_out: private-cookie"},"kuaishou")
        self.assertIn("快手创作者平台",reason)
        self.assertNotIn("主站",reason)
        self.assertNotIn("private-cookie",reason)
        self.assertIn("创作者中心",failure_reason({"error":"missing_uid:private"},"kuaishou"))
        self.assertIn("超时",failure_reason({"error":"TimeoutError secret"},"xhs"))
        self.assertIn("未能安全识别",failure_reason({"error":"secret"},"kuaishou"))

    def test_xhs_traffic_detail_reports_coverage(self):
        from mediahub.account_sync import xhs_traffic_detail
        text=xhs_traffic_detail({"notes":9,"reads":0,"impressions":7,"reason":"exposure_only"})
        self.assertIn("阅读量 0 条",text)
        self.assertIn("本轮未核实新流量",xhs_traffic_detail({"expected_notes":177,"matched_notes":0}))
        self.assertIn("7/174",xhs_traffic_detail({"expected_notes":174,"matched_notes":7}))
        self.assertIn("仅有曝光量",text)
        self.assertIn("未确认创作者中心读取授权",xhs_traffic_detail({"reason":"creator_not_authorized"}))
        self.assertEqual(xhs_traffic_detail({"reason":"secret"}),"")
        self.assertIn("流量快照已写入 2 条笔记",xhs_traffic_detail({"saved_notes":2,"save_status":"saved"}))
        self.assertIn("流量快照写入失败",xhs_traffic_detail({"saved_notes":0,"save_status":"failed"}))

    def test_kuaishou_empty_feed_not_misclassified_as_risk(self):
        from mediahub.account_sync import failure_reason
        self.assertIn("未返回可识别",failure_reason({"error":"未抓到作品:未拦截到作品数据(可能未登录/被风控/该用户无公开作品)"},"kuaishou"))
        self.assertIn("未返回可识别",failure_reason({"error":"empty_feed:快手主页未返回可识别的作品数据"},"kuaishou"))
        self.assertIn("限流",failure_reason({"error":"rate_limit"},"kuaishou"))

    def test_failed_work_sync_detailed_log_omits_upstream_error_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),
                logger=Mock(),refresh=Mock())
            account={"id":1,"platform":"douyin","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch(
                    "mediahub.account_sync.catalog.sync_account",return_value={"accepted":True}):
                self.assertTrue(service.submit(wb,1,now=10000,progress={})["accepted"])
            progress={"works_sync:1":{"started_at":"new","status":"failed",
                "error":"private-cookie secret-token"}}
            service.reconcile(progress,10030,wb.logger)
            details=[json.loads(call.args[1]) for call in wb.logger.info.call_args_list
                     if call.args and call.args[0]=="detail %s"]
            failed=next(d for d in details if d.get("task")=="work_sync" and d.get("state")=="failed")
            self.assertEqual(failed["platform"],"douyin")
            self.assertEqual(failed["account_id"],1)
            self.assertNotIn("private-cookie",json.dumps(details))
            self.assertNotIn("secret-token",json.dumps(details))

    def test_partial_creator_rows_refresh_without_marking_full_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),refresh=Mock())
            account={"id":1,"platform":"kuaishou","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch("mediahub.account_sync.catalog.sync_account"):
                self.assertTrue(service.submit(wb,1,now=10000,progress={})["accepted"])
            result={"fetched":26,"added":0,"ks_omitted_rows":4}
            progress={"works_sync:1":{"started_at":"new","status":"completed","extra":{"result":result}}}
            self.assertTrue(service.reconcile(progress,10030,wb.logger,refresh=wb.refresh))
            wb.refresh.assert_called_once()
            row=service.public()["runs"][0]
            self.assertEqual(row["status"],"partial")
            self.assertIn("26 条",row["detail"])
            self.assertIn("4 行",row["detail"])

    def test_scheduled_creator_row_is_not_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),refresh=Mock())
            account={"id":1,"platform":"kuaishou","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch("mediahub.account_sync.catalog.sync_account"):
                self.assertTrue(service.submit(wb,1,now=10000,progress={})["accepted"])
            result={"fetched":26,"added":0,"ks_scheduled_rows":1}
            progress={"works_sync:1":{"started_at":"new","status":"completed","extra":{"result":result}}}
            self.assertTrue(service.reconcile(progress,10030,wb.logger,refresh=wb.refresh))
            wb.refresh.assert_called_once()
            row=service.public()["runs"][0]
            self.assertEqual(row["status"],"completed")
            self.assertIn("26 条",row["detail"])
            self.assertIn("预约待发布 1 条",row["detail"])
            self.assertEqual(service.creator_exclusions()["1"]["pending"],1)
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch("mediahub.account_sync.catalog.sync_account"):
                self.assertTrue(service.submit(wb,1,now=20000,progress={})["accepted"])
            service.reconcile({"works_sync:1":{"started_at":"later","status":"completed",
                              "extra":{"result":{"fetched":27,"added":1}}}},20010)
            self.assertEqual(service.creator_exclusions()["1"]["pending"],0)

    def test_mismatched_work_progress_cannot_finish_another_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            service=AccountSync(Path(tmp)/"state.db")
            wb=SimpleNamespace(source=None,upstream_port=8000,upstream_status=Mock(),logger=Mock(),refresh=Mock())
            account={"id":1,"platform":"kuaishou","status":"active"}
            with patch("mediahub.account_sync.catalog.accounts",return_value=[account]),patch("mediahub.account_sync.catalog.sync_account"):
                self.assertTrue(service.submit(wb,1,now=10000,progress={})["accepted"])
            wrong={"started_at":"new","status":"completed","platform":"xhs","account_id":1}
            self.assertFalse(service.reconcile({"works_sync:1":wrong},10030))
            self.assertFalse(service.reconcile({"works_sync:1":{**wrong,"platform":"kuaishou","account_id":2}},10031))
            self.assertEqual(service.public()["runs"][0]["status"],"running")
            self.assertTrue(service.reconcile({"works_sync:1":{**wrong,"platform":"kuaishou","account_id":1}},10032))
