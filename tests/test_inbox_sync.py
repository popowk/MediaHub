import json
import tempfile
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from mediahub.inbox_sync import InboxSync


class InboxSyncTest(unittest.TestCase):
    def setUp(self):
        # Tests for the account scheduler use mock workbenches, not databases.
        candidates=patch.object(InboxSync,"history_candidates",return_value=[])
        self.candidates=candidates.start()
        self.addCleanup(candidates.stop)

    def test_active_supported_accounts_only_and_cooldown(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        accounts=[{"id":1,"platform":"douyin","status":"active"},{"id":2,"platform":"douyin","status":"invalid"},{"id":3,"platform":"xhs","status":"active"},{"id":4,"platform":"kuaishou","status":"active"},{"id":5,"platform":"shipinhao","status":"active"}]
        response=Mock(status=200)
        response.read.return_value=b'{"ok":true,"fetched":2,"added":1,"messages":1,"source":"api","text":"private"}'
        task=InboxSync()
        with patch("mediahub.inbox_sync.catalog.accounts",return_value=accounts) as directory, patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value=response
            task.run(wb)
            details=[json.loads(call.args[1]) for call in wb.logger.info.call_args_list
                     if call.args and call.args[0]=="detail %s"]
            finished=[d for d in details if d.get("task")=="dm_collect" and d.get("stage")=="finished"]
            self.assertEqual(len(finished),2)
            self.assertEqual(finished[0]["platform"],"douyin")
            self.assertEqual(finished[0]["state"],"collected")
            self.assertEqual(finished[0]["fetched"],2)
            self.assertEqual(finished[0]["added"],1)
            self.assertIn("elapsed_ms",finished[0])
            self.assertNotIn("private",json.dumps(details))
            self.assertEqual(connection.call_count,2)
            self.assertEqual([c.args[:2] for c in connection.return_value.request.call_args_list],
                             [("POST","/api/accounts/1/dm/sync"),("POST","/api/accounts/3/dm/sync")])
            directory.assert_called_with(wb.source)
            result=task.public()
            self.assertEqual(result["state"],"finished")
            self.assertFalse(result["running"])
            self.assertEqual(len(result["accounts"]),2)
            self.assertNotIn("private",json.dumps(result))
            task.run(wb)
            self.assertEqual(connection.call_count,2)

    def test_unavailable_does_not_collect(self):
        wb=Mock()
        wb.upstream_status.status.return_value={"ready":False}
        task=InboxSync()
        with patch("mediahub.inbox_sync.catalog.accounts") as directory:
            task.run(wb)
            directory.assert_not_called()
        self.assertEqual(task.public()["state"],"unavailable")

    def test_ambiguous_request_not_replayed(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        task=InboxSync()
        with patch("mediahub.inbox_sync.catalog.accounts",return_value=[{"id":1,"platform":"douyin","status":"active"}]), patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.side_effect=TimeoutError()
            task.run(wb)
            self.assertEqual(task.public()["accounts"][0]["state"],"uncertain")
            task.run(wb)
            self.assertEqual(connection.call_count,1)

    def test_persistent_settings_and_shared_manual_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            self.assertTrue(task.public()["enabled"])
            self.assertEqual(task.public()["minutes"],15)
            task.configure(False,30)
            restored=InboxSync(path)
            self.assertFalse(restored.public()["enabled"])
            self.assertEqual(restored.public()["minutes"],30)
            wb=Mock(upstream_port=53271)
            wb.stop_event=threading.Event()
            wb.upstream_status.status.return_value={"ready":True}
            a={"id":1,"platform":"douyin","status":"active"}
            with patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":2}'
                restored.tick(wb)
                connection.assert_not_called()
                self.assertEqual(restored.sync_one(wb,a,automatic=True)["state"],"disabled")
                self.assertEqual(restored.sync_one(wb,a)["state"],"collected")
                restored=InboxSync(path)
                self.assertEqual(restored.sync_one(wb,a)["state"],"deferred")
                self.assertEqual(connection.call_count,1)
                with self.assertRaises(ValueError):
                    restored.sync_one(wb,{"id":3,"platform":"kuaishou","status":"active"})
                self.assertEqual(connection.call_count,1)
            with self.assertRaises(ValueError):
                restored.configure(True,1)

    def test_background_tick_does_not_require_browser(self):
        task=InboxSync()
        wb=Mock()
        wb.stop_event=threading.Event()
        with patch.object(task,"start") as start:
            task.tick(wb)
            start.assert_called_once_with(wb,automatic=True)
            task.tick(wb)
            start.assert_called_once()

    def test_changed_threads_are_filled_with_bounded_requests(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":1,"platform":"douyin","status":"active"}
        self.candidates.return_value=[
            {"conv_id":f"thread:{i}","known":15 if i==0 else 1,
             "newest":100 if i==0 else 0,"last_time":100} for i in range(6)]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            with patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection, patch("mediahub.inbox_sync.catalog.call",return_value={"ok":True,"fetched":30}) as history:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":6}'
                result=task.sync_one(wb,account)
                self.assertEqual(result["history_checked"],3)
                self.assertEqual(result["history_fetched"],90)
                self.assertEqual(history.call_count,3)
                self.assertTrue(all("/fetch-history" in c.args[1] for c in history.call_args_list))
                self.assertFalse(any("thread%3A0" in c.args[1] for c in history.call_args_list))
                restored=InboxSync(path)
                self.assertEqual(restored.sync_one(wb,account)["state"],"deferred")
                self.assertFalse(restored.reserve_history(account,"thread:1",__import__("time").time()))

    def test_history_pruning_batched_without_shortening_cooldowns(self):
        import time
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            task=InboxSync(Path(tmp)/"notifications.sqlite")
            account={"id":1,"platform":"xhs"}
            now=int(time.time())
            statements=[]
            original=task.connect
            def traced():
                db=original()
                db.set_trace_callback(statements.append)
                return db
            with patch.object(task,"connect",side_effect=traced):
                self.assertTrue(task.reserve_history(account,"short",now,interval=10))
                for i in range(200):
                    self.assertTrue(task.reserve_history(account,str(i),now+1))
                self.assertFalse(task.reserve_history(account,"short",now+5))
                self.assertTrue(task.reserve_history(account,"short",now+11))
                self.assertEqual(sum(q.startswith("DELETE FROM inbox_history_due") for q in statements),1)
                self.assertTrue(task.reserve_history(account,"next",now+61))
                self.assertEqual(sum(q.startswith("DELETE FROM inbox_history_due") for q in statements),2)
            restored=InboxSync(task.path)
            self.assertFalse(restored.reserve_history(account,"short",now+62))
            self.assertTrue(restored.reserve_history(account,"short",now+912))
            with closing(task.connect()) as db:
                self.assertTrue(any(r[1]=="inbox_history_expiry" for r in db.execute("PRAGMA index_list(inbox_history_due)")))

    def test_history_stops_on_upstream_deferral(self):
        wb=Mock()
        wb.stop_event=threading.Event()
        account={"id":1,"platform":"douyin","status":"active"}
        self.candidates.return_value=[{"conv_id":str(i),"known":0,"newest":0,"last_time":100} for i in range(5)]
        task=InboxSync()
        with patch("mediahub.inbox_sync.catalog.call",return_value={"ok":True,"skipped":True}) as history:
            result=task.fill_history(wb,account,False)
            self.assertEqual(result["history_deferred"],1)
            self.assertEqual(history.call_count,1)
        task.gate.acquire()
        try:
            self.assertTrue(task.manual_history(wb,1,"1")["busy"])
        finally:
            task.gate.release()

    def test_xhs_uses_its_existing_history_api(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        a={"id":2,"platform":"xhs","status":"active"}
        self.candidates.return_value=[{"conv_id":"xhs:1","known":2,"newest":99,"last_time":100}]
        task=InboxSync()
        with patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection, patch("mediahub.inbox_sync.catalog.call",return_value={"ok":True,"fetched":10}) as history:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'{"ok":true,"fetched":1}'
            result=task.sync_one(wb,a)
            self.assertEqual(result["history_fetched"],10)
            self.candidates.assert_called_once_with(wb,a)
            self.assertEqual(history.call_args.args[1],"/api/accounts/2/dm/conversations/xhs%3A1/fetch-history")

    def test_kuaishou_cannot_start_inbox_sync_even_with_experimental_flag(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        task=InboxSync()
        a={"id":3,"platform":"kuaishou","status":"active"}
        with patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            for automatic in (True,False):
                with self.assertRaises(ValueError):
                    task.sync_one(wb,a,automatic=automatic,experimental=True)
            connection.assert_not_called()

    def test_video_channel_auto_read_is_explicit_persistent_and_bounded(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        accounts=[{"id":5,"platform":"shipinhao","status":"active"},{"id":6,"platform":"kuaishou","status":"active"}]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            self.assertFalse(task.public()["channels_enabled"])
            with patch("mediahub.inbox_sync.catalog.accounts",return_value=accounts),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":2,"messages":12,"partial":true,"under_ten":1}'
                task.run(wb,automatic=True)
                connection.assert_not_called()
                task.configure(True,15,True)
                task=InboxSync(path)
                self.assertTrue(task.public()["channels_enabled"])
                task.run(wb,automatic=True)
                self.assertEqual(connection.call_count,1)
                self.assertEqual(connection.return_value.request.call_args.args[1],"/api/accounts/5/dm/sync?mediahub_channels=true")
                result=task.public()["accounts"][0]
                self.assertTrue(result["experimental"])
                self.assertTrue(result["partial"])
                self.assertEqual(result["under_ten"],1)
                self.assertEqual(result["next_due"]-result["finished"],300)
                self.candidates.assert_not_called()
                task.run(wb,automatic=True)
                self.assertEqual(connection.call_count,1)
                task.configure(True,15,False)
                self.assertFalse(InboxSync(path).public()["channels_enabled"])
                with self.assertRaises(ValueError):
                    task.configure(True,15,"yes")

    def test_deferred_history_gets_separate_scheduler_turn(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        a={"id":2,"platform":"douyin","status":"active"}
        task=InboxSync()
        self.candidates.return_value=[{"conv_id":"thread","known":2,"newest":99,"last_time":100}]
        with patch("mediahub.inbox_sync.catalog.accounts",return_value=[a]),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection,patch("mediahub.inbox_sync.catalog.call",side_effect=[{"ok":True,"skipped":True},{"ok":True,"fetched":10},{"ok":True,"fetched":10}]) as history:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'{"ok":true,"fetched":1}'
            task.run(wb,automatic=True)
            self.assertEqual(task.results[2]["history_deferred"],1)
            task.next_due[2]=0
            task.history_due.clear()
            task.run(wb,automatic=True)
            self.assertEqual(connection.call_count,1)
            self.assertEqual(history.call_count,2)
            self.assertEqual(task.results[2]["state"],"history_only")
            self.assertEqual(task.results[2]["history_fetched"],10)
            task.next_due[2]=0
            task.history_due.clear()
            task.run(wb,automatic=True)
            self.assertEqual(connection.call_count,2)
            self.assertEqual(task.results[2]["state"],"collected")

    def test_video_channel_manual_refresh_uses_shorter_local_interval(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        a={"id":1,"platform":"shipinhao","status":"active"}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            task.configure(True,15,True)
            # Migrate an older persisted generic 400 without clearing state.
            task.save(1,"shipinhao",{"state":"upstream_error","http_status":400,"finished":10000},13600)
            task=InboxSync(path)
            with patch("mediahub.inbox_sync.time.time",return_value=10299),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                blocked=task.sync_one(wb,a,experimental=True)
                self.assertEqual(blocked["cooldown_scope"],"local")
                self.assertEqual(blocked["next_due"],10300)
                self.assertEqual(blocked["previous_state"],"upstream_error")
                connection.assert_not_called()
            with patch("mediahub.inbox_sync.time.time",return_value=10300),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":1,"messages":10}'
                self.assertEqual(task.sync_one(wb,a,automatic=True)["next_due"],13600)
                connection.assert_not_called()
                result=task.sync_one(wb,a,experimental=True)
                self.assertEqual(result["state"],"collected")
                self.assertEqual(result["next_due"],10600)
                connection.assert_called_once()
                self.assertEqual(task.next_due[1],10600)
                self.assertEqual(task.public()["accounts"][0]["manual_next_due"],10600)
                self.assertEqual(task.sync_one(wb,a,experimental=True)["state"],"deferred")

    def test_channels_automatic_spacing_stays_separate_from_protected_deferrals(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":5,"platform":"shipinhao","status":"active"}
        for reason,extra,automatic,delay in (
                ("尚未达到该操作最小间隔",{},True,300),("账号操作节奏等待中",{},True,300),
                ("kind_gap",{},True,300),("operation_pacing",{},True,300),
                ("probe_only",{},True,3600),("cooldown",{},True,3600),
                ("manual_review_required",{},True,3600),("session_rest",{},True,3600),
                ("kind_gap",{"retry_after_seconds":1800},True,3600),
                ("kind_gap",{"fetched":1},True,3600),("kind_gap",{"ok":False},True,3600),
                ("kind_gap",{"partial":True},True,3600),("kind_gap",{},False,3600),
                ("kind_gap:other",{},True,3600),("operation_pacing",{"fetched":False},True,3600)):
            with self.subTest(reason=reason,extra=extra,auto=automatic), tempfile.TemporaryDirectory() as tmp, patch(
                    "mediahub.inbox_sync.time.time",return_value=10000) as clock,patch(
                    "mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                path=Path(tmp)/"poll.sqlite"
                task=InboxSync(path)
                task.configure(True,5,True)
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=json.dumps(dict({"ok":True,"skipped":True,"reason":reason,
                                                           "fetched":0},**extra)).encode()
                result=task.sync_one(wb,account,automatic=automatic,experimental=not automatic)
                self.assertEqual(result["state"],"deferred")
                self.assertEqual(result["next_due"],10000+delay)
                clock.return_value=10000+delay-1
                again=InboxSync(path)
                self.assertEqual(again.sync_one(wb,account,automatic=True)["next_due"],10000+delay)
                self.assertEqual(connection.call_count,1)
                if delay==300:
                    clock.return_value+=1
                    response.read.return_value=b'{"ok":true,"fetched":1,"messages":1}'
                    self.assertEqual(again.sync_one(wb,account,automatic=True)["state"],"collected")
                    self.assertEqual(connection.call_count,2)

    def test_video_channel_manual_refresh_respects_full_risk_cooldowns(self):
        for state,fields in (("deferred",{}),("uncertain",{}),("login_required",{}),
                             ("verification_required",{}),("rate_limited",{}),
                             ("upstream_error",{"http_status":400,"business_code":-1}),
                             ("upstream_error",{"http_status":400,"remote_http":403})):
            with self.subTest(state=state,fields=fields):
                previous={"platform":"shipinhao","state":state,"finished":10000,**fields}
                self.assertEqual(InboxSync.manual_due("shipinhao",previous,13600),13600)
        self.assertEqual(InboxSync.manual_due("kuaishou",{"platform":"kuaishou","state":"collected","finished":10000},13600),13600)

    def test_http_rate_limit_preserved_for_non_json_and_oversized_bodies(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        cases=((429,b"Too Many Requests","douyin"),
               (429,b"x"*16385,"xhs"),
               (400,b'{"detail":"stage=get-history-msg; remote_http=429"}',"shipinhao"))
        for status,body,platform in cases:
            with self.subTest(status=status,platform=platform),tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/"notifications.sqlite"
                task=InboxSync(path)
                account={"id":1,"platform":platform,"status":"active"}
                experimental=platform=="shipinhao"
                with patch("mediahub.inbox_sync.time.time",return_value=10000),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                    response=connection.return_value.getresponse.return_value
                    response.status=status
                    response.read.return_value=body
                    result=task.sync_one(wb,account,experimental=experimental)
                    self.assertEqual(result["state"],"rate_limited")
                    self.assertEqual(result["next_due"],13600)
                    self.candidates.assert_not_called()
                task=InboxSync(path)
                with patch("mediahub.inbox_sync.time.time",return_value=13599),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                    blocked=task.sync_one(wb,account,experimental=experimental)
                    self.assertEqual(blocked["state"],"deferred")
                    self.assertEqual(blocked["previous_state"],"rate_limited")
                    self.assertEqual(blocked["next_due"],13600)
                    connection.assert_not_called()

    def test_legacy_video_channel_http_201_cooldown_migrates_for_manual_only(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":1,"platform":"shipinhao","status":"active"}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            task.configure(True,15,True)
            task.save(1,"shipinhao",{"state":"upstream_error","http_status":400,
                       "remote_http":201,"stage":"get-finder-username","finished":10000},13600)
            task=InboxSync(path)
            self.assertEqual(task.public()["accounts"][0]["manual_next_due"],10300)
            with patch("mediahub.inbox_sync.time.time",return_value=10299),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                self.assertEqual(task.sync_one(wb,account,experimental=True)["next_due"],10300)
                connection.assert_not_called()
            with patch("mediahub.inbox_sync.time.time",return_value=10300),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                self.assertEqual(task.sync_one(wb,account,automatic=True)["next_due"],13600)
                connection.assert_not_called()
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":0}'
                self.assertEqual(task.sync_one(wb,account,experimental=True)["state"],"empty")
                connection.assert_called_once()
        previous={"platform":"shipinhao","state":"upstream_error","http_status":400,
                  "remote_http":201,"stage":"get-finder-username","finished":10000}
        for override in ({"business_code":123},{"state":"verification_required"},
                         {"state":"rate_limited"},{"stage":"unknown"},{"remote_http":403}):
            self.assertEqual(InboxSync.manual_due("shipinhao",{**previous,**override},13600),13600)

    def test_confirmed_manual_retry_of_failed_collection(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":1,"platform":"shipinhao","status":"active"}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            task.configure(True,15,True)
            task.save(1,"shipinhao",{"state":"upstream_error","http_status":400,
                       "remote_http":201,"stage":"get-finder-username","finished":10000},13600)
            task=InboxSync(path)
            with patch("mediahub.inbox_sync.time.time",return_value=10001),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                blocked=task.sync_one(wb,account,experimental=True)
                self.assertEqual(blocked["force_retry_at"],10000)
                self.assertNotIn("force_retry_at",task.sync_one(wb,account,automatic=True))
                with self.assertRaises(ValueError):
                    task.sync_one(wb,account,experimental=True,force_retry_at=9999)
                with self.assertRaises(ValueError):
                    task.sync_one(wb,account,automatic=True,force_retry_at=10000)
                connection.assert_not_called()
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":1}'
                result=task.sync_one(wb,account,experimental=True,force_retry_at=10000)
                self.assertEqual(result["state"],"collected")
                connection.assert_called_once()
                with self.assertRaises(ValueError):
                    task.sync_one(wb,account,experimental=True,force_retry_at=10000)
                connection.assert_called_once()

    def test_confirmed_retry_never_overrides_platform_risk_or_uncertainty(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":1,"platform":"douyin","status":"active"}
        task=InboxSync()
        cases=[{"state":state} for state in ("deferred","uncertain","syncing","rate_limited",
                    "login_required","verification_required","unsupported","collected","empty")]
        cases.extend({"state":"upstream_error",**fields} for fields in (
            {"remote_http":429},{"http_status":403},{"business_code":123},{"remote_http":401}))
        with patch("mediahub.inbox_sync.time.time",return_value=10001),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            for previous in cases:
                with self.subTest(previous=previous):
                    task.save(1,"douyin",{"finished":10000,**previous},13600)
                    self.assertNotIn("force_retry_at",task.sync_one(wb,account))
                    with self.assertRaises(ValueError):
                        task.sync_one(wb,account,force_retry_at=10000)
            connection.assert_not_called()
            task.save(1,"douyin",{"state":"upstream_error","finished":10000},13600)
            task.gate.acquire()
            try:
                self.assertEqual(task.sync_one(wb,account,force_retry_at=10000)["state"],"busy")
            finally:
                task.gate.release()
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'{"ok":true,"fetched":0,"skipped":true}'
            self.assertEqual(task.sync_one(wb,account,force_retry_at=10000)["state"],"deferred")
            self.assertNotIn("force_retry_at",task.sync_one(wb,account))
            connection.assert_called_once()

    def test_video_channel_success_cooldown_migration_keeps_failures_protected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            for ident,state in enumerate(("collected","empty","rate_limited","deferred","uncertain","upstream_error"),1):
                task.save(ident,"shipinhao",{"state":state,"finished":10000,"next_due":13600},13600)
            task=InboxSync(path)
            self.assertEqual(task.public()["channels_minimum_minutes"],5)
            self.assertEqual(task.next_due[1],10300)
            self.assertEqual(task.next_due[2],10300)
            for ident in range(3,7):
                self.assertEqual(task.next_due[ident],13600)
            self.assertEqual(task.results[1]["next_due"],10300)

    def test_five_minute_general_polling_respects_upstream_deferral(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":1,"platform":"xhs","status":"active"}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            task.configure(True,5)
            task=InboxSync(path)
            self.assertEqual(task.public()["minutes"],5)
            with patch("mediahub.inbox_sync.time.time",return_value=10000),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":0}'
                result=task.sync_one(wb,account,automatic=True)
                self.assertEqual(result["state"],"empty")
                self.assertEqual(result["next_due"],10300)
            with patch("mediahub.inbox_sync.time.time",return_value=10300),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"skipped":true,"fetched":0}'
                result=task.sync_one(wb,account,automatic=True)
                self.assertEqual(result["state"],"deferred")
                self.assertEqual(result["next_due"],11200)

    def test_shorter_interval_reschedules_success_only_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            for ident,platform,state,extra in (
                (1,"douyin","collected",{}),(2,"xhs","empty",{}),
                (3,"xhs","deferred",{}),(4,"douyin","rate_limited",{}),
                (5,"shipinhao","collected",{}),(6,"xhs","collected",{"history_deferred":1}),
                (7,"douyin","uncertain",{}),(8,"xhs","collected",{"history_failed":1})):
                task.save(ident,platform,{"state":state,"finished":10000,"next_due":10900,**extra},10900)
            task.configure(True,5)
            self.assertEqual(task.next_due[1],10300)
            self.assertEqual(task.next_due[2],10300)
            self.assertTrue(all(task.next_due[i]==10900 for i in range(3,9)))
            restored=InboxSync(path)
            self.assertEqual(restored.next_due[1],10300)
            self.assertEqual(restored.next_due[2],10300)
            self.assertEqual(restored.results[1]["next_due"],10300)
            self.assertEqual(restored.next_due[3],10900)


    def test_local_connection_refusal_recovers_without_platform_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            task=InboxSync(path)
            task.configure(True,5,True)
            wb=Mock(upstream_port=53271)
            wb.stop_event=threading.Event()
            wb.upstream_status.status.return_value={"ready":True}
            account={"id":5,"platform":"shipinhao","status":"active"}
            with patch("mediahub.inbox_sync.time.time",return_value=10000),patch(
                    "mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                conn=connection.return_value
                conn.connect.side_effect=ConnectionRefusedError()
                result=task.sync_one(wb,account,automatic=True)
                self.assertEqual((result["state"],result["next_due"]),("unavailable",10060))
                conn.request.assert_not_called()
                conn.close.assert_called_once()
            task=InboxSync(path)
            with patch("mediahub.inbox_sync.time.time",return_value=10059),patch(
                    "mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                self.assertEqual(task.sync_one(wb,account,automatic=True)["state"],"deferred")
                connection.assert_not_called()
            with patch("mediahub.inbox_sync.time.time",return_value=10060),patch(
                    "mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                wb.upstream_status.status.return_value={"ready":False}
                self.assertEqual(task.sync_one(wb,account,automatic=True)["state"],"unavailable")
                connection.assert_not_called()
                wb.upstream_status.status.return_value={"ready":True}
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.read.return_value=b'{"ok":true,"fetched":0,"added":0}'
                result=task.sync_one(wb,account,automatic=True)
                self.assertIn(result["state"],("empty","collected"))
                self.assertEqual(result["next_due"],10360)
                connection.return_value.request.assert_called_once()
                response.close.assert_called_once()

    def test_ambiguous_connection_or_post_dispatch_failure_keeps_channels_cooldown(self):
        account={"id":5,"platform":"shipinhao","status":"active"}
        for phase,error in (("connect",TimeoutError()),("request",ConnectionRefusedError()),
                            ("getresponse",TimeoutError())):
            with self.subTest(phase=phase):
                task=InboxSync()
                task.configure(True,5,True)
                wb=Mock(upstream_port=53271)
                wb.stop_event=threading.Event()
                wb.upstream_status.status.return_value={"ready":True}
                with patch("mediahub.inbox_sync.time.time",return_value=10000),patch(
                        "mediahub.inbox_sync.http.client.HTTPConnection") as connection:
                    getattr(connection.return_value,phase).side_effect=error
                    result=task.sync_one(wb,account,automatic=True)
                    self.assertEqual((result["state"],result["next_due"]),("uncertain",13600))
                    connection.return_value.close.assert_called_once()

    def test_backend_outage_rechecks_local_readiness_without_shortening_account_cooldowns(self):
        task=InboxSync()
        task.next_tick=130
        task.save(3,"xhs",{"state":"rate_limited","finished":10000},13600)
        wb=Mock()
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":False}
        with patch("mediahub.inbox_sync.time.monotonic",return_value=100),patch(
                "mediahub.inbox_sync.catalog.accounts") as accounts:
            task.run(wb,automatic=True)
            accounts.assert_not_called()
        self.assertEqual(task.state,"unavailable")
        self.assertEqual(task.next_tick,105)
        self.assertEqual(task.next_due[3],13600)

    def test_backend_outage_mid_sweep_preserves_unprocessed_accounts(self):
        task=InboxSync()
        task.next_tick=130
        wb=Mock()
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        accounts=[{"id":i,"platform":"xhs","status":"active"} for i in (1,2)]
        with patch("mediahub.inbox_sync.time.monotonic",return_value=100),patch(
                "mediahub.inbox_sync.catalog.accounts",return_value=accounts),patch.object(
                task,"sync_one",return_value={"state":"unavailable"}) as sync:
            task.run(wb,automatic=True)
            sync.assert_called_once_with(wb,accounts[0],automatic=True)
        self.assertEqual(task.state,"unavailable")
        self.assertEqual(task.next_tick,105)
        self.assertNotIn(2,task.next_due)

    def test_account_failure_does_not_starve_later_accounts_or_shorten_cooldown(self):
        task=InboxSync()
        wb=Mock()
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        accounts=[{"id":1,"platform":"douyin","status":"active"},
                  {"id":2,"platform":"xhs","status":"active"}]
        def sync(wb, account, **kwargs):
            if account["id"]==1:
                task.save(1,"douyin",{"state":"syncing","started":10000},15000)
                raise RuntimeError("private response body")
            return {"state":"collected"}
        with patch("mediahub.inbox_sync.time.time",return_value=10000),patch(
                "mediahub.inbox_sync.catalog.accounts",return_value=accounts),patch.object(
                task,"sync_one",side_effect=sync) as collect:
            task.run(wb,automatic=True)
            self.assertEqual([c.args[1]["id"] for c in collect.call_args_list],[1,2])
            self.assertEqual(task.next_due[1],15000)
            self.assertEqual(task.results[1]["state"],"uncertain")
            self.assertEqual(task.state,"error")
            task.run(wb,automatic=True)
            self.assertEqual([c.args[1]["id"] for c in collect.call_args_list],[1,2,2])
        details=[json.loads(c.args[1]) for c in wb.logger.info.call_args_list
                 if c.args[0]=="detail %s"]
        self.assertEqual(details[-1]["account_id"],1)
        self.assertNotIn("private response body",json.dumps(details))

    def test_native_deferral_reason_is_safe_and_logged_without_shortening_cooldown(self):
        from mediahub.native_gateway import dm_sync_result
        self.assertEqual(dm_sync_result(200,b'{"ok":true,"skipped":true,"reason":"kind_gap:private"}')["defer_reason"],"kind_gap")
        self.assertEqual(dm_sync_result(200,b'{"ok":true,"skipped":true,"reason":"private customer body"}')["defer_reason"],"unknown")
        raw=json.dumps({"ok":True,"skipped":True,"reason":"尚未达到该操作最小间隔"}).encode()
        self.assertEqual(dm_sync_result(200,raw)["defer_reason"],"kind_gap")
        raw=json.dumps({"ok":True,"skipped":True,"reason":"平台要求人工验证；原记录：private body"}).encode()
        self.assertEqual(dm_sync_result(200,raw)["defer_reason"],"manual_review_required")
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        task=InboxSync()
        task.configure(True,5,True)
        account={"id":5,"platform":"shipinhao","status":"active"}
        with patch("mediahub.inbox_sync.time.time",return_value=10000),patch(
                "mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'{"ok":true,"skipped":true,"reason":"session_rest:private body"}'
            result=task.sync_one(wb,account,automatic=True)
            self.assertEqual(result["next_due"],13600)
            self.assertEqual(result["defer_reason"],"session_rest")
        details=[json.loads(c.args[1]) for c in wb.logger.info.call_args_list
                 if c.args[0]=="detail %s"]
        self.assertEqual(details[-1]["defer_reason"],"session_rest")
        self.assertNotIn("private body",json.dumps(details))

    def test_channels_health_logs_state_changes_not_heartbeats_or_raw_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=InboxSync(Path(tmp)/"notifications.sqlite")
            task.configure(True,5,True)
            wb=Mock()
            health={"state":"observing","account_id":5,"heartbeat":100,
                    "last_response":99,"native_schema":"valid_msg_list",
                    "last_native_row_count":3,"last_native_verified_count":2,
                    "secret":"private customer body"}
            with patch("mediahub.shipinhao_live.public_status",return_value=health) as status:
                task.log_channels_health(wb)
                health["heartbeat"]=110
                health["last_response"]=109
                task.log_channels_health(wb)
                health.update(state="stopped",reason="response_idle")
                task.log_channels_health(wb)
            rows=[json.loads(c.args[1]) for c in wb.logger.info.call_args_list
                  if c.args[0]=="detail %s"]
            self.assertEqual(len(rows),2)
            self.assertEqual((rows[0]["platform"],rows[0]["state"],rows[0]["verified_rows"]),
                             ("shipinhao","observing",2))
            self.assertEqual((rows[1]["state"],rows[1]["exit_reason"]),("stopped","response_idle"))
            self.assertNotIn("private customer body",json.dumps(rows))

class NativeTransportIsolationTest(unittest.TestCase):
    def test_account_409_does_not_stop_other_accounts(self):
        task=InboxSync()
        wb=Mock()
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        accounts=[{"id":1,"platform":"douyin","status":"active"},
                  {"id":2,"platform":"xhs","status":"active"}]
        with patch("mediahub.inbox_sync.catalog.accounts",return_value=accounts),patch.object(
                task,"sync_one",side_effect=[{"state":"unavailable","http_status":409},{"state":"collected"}]) as sync:
            task.run(wb,automatic=True)
            self.assertEqual([c.args[1]["id"] for c in sync.call_args_list],[1,2])
            self.assertEqual(task.state,"finished")

    def test_async_submission_is_not_empty(self):
        from mediahub.native_gateway import dm_sync_result
        raw=lambda **kwargs:json.dumps({"ok":True,"queued":True,"fetched":0,**kwargs}).encode()
        self.assertEqual(dm_sync_result(200,raw(task_key="dm_sync:1"))["state"],"submitted")
        self.assertEqual(dm_sync_result(200,raw(task_key="dm_sync:1",already_running=True))["defer_reason"],"already_running")
        self.assertEqual(dm_sync_result(200,raw(task_key="other"))["state"],"invalid_response")

    def test_local_cooldown_keeps_safe_guard_reason(self):
        task=InboxSync()
        wb=Mock()
        wb.stop_event=threading.Event()
        account={"id":1,"platform":"shipinhao","status":"active"}
        task.save(1,"shipinhao",{"state":"deferred","defer_reason":"session_rest","http_status":200,"finished":10000},13600)
        with patch("mediahub.inbox_sync.time.time",return_value=10001):
            result=task.sync_one(wb,account,experimental=True)
            self.assertEqual(result["defer_reason"],"session_rest")
            self.assertEqual(result["next_due"],13600)

class EmptyHistoryTurnTest(unittest.TestCase):
    def test_no_remote_history_work_falls_through_to_normal_summary(self):
        task=InboxSync()
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        account={"id":2,"platform":"douyin","status":"active"}
        task.save(2,"douyin",{"state":"collected","history_deferred":1,"finished":10000},10000)
        with patch("mediahub.inbox_sync.time.time",return_value=10100),patch.object(task,"history_candidates",return_value=[]),patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'{"ok":true,"fetched":1}'
            result=task.sync_one(wb,account,automatic=True,history_only=True)
            self.assertEqual(result["state"],"collected")
            self.assertEqual(connection.call_count,1)
            self.assertEqual(task.results[2]["state"],"collected")
