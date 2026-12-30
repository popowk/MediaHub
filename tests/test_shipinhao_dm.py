import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mediahub import shipinhao_dm as dm


class VideoChannelAdapterTest(unittest.TestCase):
    def test_identity_and_direction_are_not_invented(self):
        now=int(time.time())-5
        rows=[
            {"sessionId":"thread","svrMsgId":9007199254740993,"ts":now,"fromUsername":"peer","toUsername":"self","textMsg":{"content":"incoming"}},
            {"sessionId":"thread","svrMsgId":"out","ts":now,"fromUsername":"self","toUsername":"peer","textMsg":{"content":"outgoing"}},
            {"sessionId":"thread","svrMsgId":"unknown","ts":now,"textMsg":{"content":"unknown"}},
            {"sessionId":"thread","ts":now,"textMsg":{"content":"no id"}},
            {"sessionId":"thread","svrMsgId":"bad","ts":0,"textMsg":{"content":"bad timestamp"}},
        ]
        out=dm.normalize(rows+rows[:1],{"thread":{"username":"peer","nickname":"Customer"}},"self")
        self.assertEqual(len(out),1)
        self.assertEqual(out[0]["peer_nickname"],"Customer")
        self.assertEqual(len(out[0]["messages"]),3)
        by_id={m["msg_id"]:m for m in out[0]["messages"]}
        self.assertEqual(by_id["9007199254740993"]["direction"],"in")
        self.assertEqual(by_id["out"]["direction"],"out")
        self.assertEqual(by_id["unknown"]["direction"],"unknown")

    def test_bounded_read_collection_uses_existing_page_and_preserves_ids(self):
        now=int(time.time())-5
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock())
        result=[
            {"data":{"finderUsername":"self"}},
            {"data":{"msg":[{"sessionId":"t","svrMsgId":9007199254740993+i,"ts":now+i,"fromUsername":"peer","toUsername":"self","textMsg":{"content":str(i)}} for i in range(12)],"isContinue":False}},
            {"data":{"sessionInfo":[{"sessionId":"t","username":"peer","nickname":"Customer"}]}},
        ]
        page.evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps(r)} for r in result])
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page))
        threads,err=asyncio.run(dm.collect(manager,object()))
        self.assertEqual(err,"")
        self.assertEqual(len(threads[0]["messages"]),12)
        self.assertEqual(threads[0]["messages"][0]["msg_id"],"9007199254740993")
        urls=[c.args[1]["url"] for c in page.evaluate.call_args_list]
        self.assertEqual(urls,[dm.ORIGIN+dm.PREFIX+n for n in ("get-finder-username","get-history-msg","get-session-info")])
        page.close.assert_awaited_once()

    def test_permission_failure_stops_without_retry(self):
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock(),
                             evaluate=AsyncMock(return_value={"status":403}))
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page))
        threads,err=asyncio.run(dm.collect(manager,object()))
        self.assertEqual(threads,[])
        self.assertTrue(err.startswith("verification_required:"))
        page.evaluate.assert_awaited_once()
        page.close.assert_awaited_once()

    def test_unverified_endpoint_and_wrong_origin_are_blocked(self):
        page=SimpleNamespace(url=dm.PAGE,evaluate=AsyncMock())
        with self.assertRaises(dm.ReadError):
            asyncio.run(dm.read(page,"send-msg",{}))
        page.url="https://example.org/platform/private_msg"
        with self.assertRaises(dm.ReadError):
            asyncio.run(dm.read(page,"get-history-msg",{}))
        page.evaluate.assert_not_awaited()

    def test_unknown_schema_is_not_empty_success(self):
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock(),
            evaluate=AsyncMock(side_effect=[{"status":200,"body":'{"data":{"finderUsername":"self"}}'},
                                            {"status":200,"body":'{"data":{}}'}]))
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page))
        threads,err=asyncio.run(dm.collect(manager,object()))
        self.assertEqual(threads,[])
        self.assertTrue(err.startswith("invalid_response:"))

    def test_terminal_history_cursor_is_used_for_latest_messages(self):
        now=int(time.time())-100
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock())
        history=[{"sessionId":"thread","svrMsgId":str(i),"ts":now+i,"textMsg":{"content":str(i)}} for i in range(1,11)]
        fresh=[{"sessionId":"thread","svrMsgId":"11","ts":now+11,"textMsg":{"content":"new"}}]
        page.evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":d})} for d in [
            {"finderUsername":"self"},
            {"msg":history,"cookie":"terminal","isContinue":False},
            {"msg":fresh+history[-1:],"cookie":"new-cursor","isContinue":False},
            {"sessionInfo":[{"sessionId":"thread","username":"peer","nickname":"Customer"}]},
        ]])
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
        identity=object()
        threads,err=asyncio.run(dm.collect(manager,identity))
        self.assertEqual(err,"")
        self.assertEqual(len(threads[0]["messages"]),11)
        self.assertFalse(threads[0]["collection_limited"])
        self.assertEqual(threads[0]["last_text"],"new")
        call=page.evaluate.call_args_list[2].args[1]
        self.assertEqual(call["url"],dm.ORIGIN+dm.PREFIX+"get-new-msg")
        self.assertEqual(call["payload"],{"cookie":"terminal"})
        manager.finish_page.assert_awaited_once_with(identity,page)
        page.close.assert_not_awaited()

    def test_repeated_cursor_never_advances_to_new_messages(self):
        page=SimpleNamespace(url=dm.PAGE,evaluate=AsyncMock(side_effect=[
            {"status":200,"body":json.dumps({"data":{"msg":[],"cookie":"A","isContinue":True}})},
            {"status":200,"body":json.dumps({"data":{"msg":[],"cookie":"B","isContinue":True}})},
            {"status":200,"body":json.dumps({"data":{"msg":[],"cookie":"A","isContinue":True}})},
        ]))
        rows,cursor,complete=asyncio.run(dm.read_pages(page,"get-history-msg","",3,1000))
        self.assertEqual(rows,[])
        self.assertFalse(complete)
        self.assertEqual(cursor,"B")
        self.assertEqual(page.evaluate.await_count,3)

    def test_truncated_window_does_not_report_complete(self):
        page=SimpleNamespace(url=dm.PAGE,evaluate=AsyncMock(return_value={
            "status":200,"body":json.dumps({"data":{"msg":[{},{}],"cookie":"end","isContinue":False}})
        }))
        rows,_,complete=asyncio.run(dm.read_pages(page,"get-history-msg","",3,1))
        self.assertEqual(len(rows),1)
        self.assertFalse(complete)

    def test_partial_history_retains_messages_without_claiming_full_coverage(self):
        now=int(time.time())-10
        msg={"sessionId":"t","svrMsgId":"one","ts":now,"textMsg":{"content":"recent"}}
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock(),
            evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":d})} for d in [
                {"finderUsername":"self"},
                {"msg":[msg],"cookie":"A","isContinue":True},
                {"msg":[msg],"cookie":"A","isContinue":True},
                {"sessionInfo":[{"sessionId":"t","username":"peer"}]},
            ]]))
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
        threads,err=asyncio.run(dm.collect(manager,object()))
        self.assertEqual(err,"")
        self.assertEqual(len(threads[0]["messages"]),1)
        self.assertTrue(threads[0]["collection_limited"])
        self.assertFalse(any(c.args[1]["url"].endswith("get-new-msg") for c in page.evaluate.call_args_list))

    def test_identity_business_error_needs_first_party_login_evidence(self):
        from unittest.mock import patch
        from mediahub.native_gateway import dm_sync_result
        for code,redirect,state in ((300342,"/login.html?next=private","login_required"),
                                    (300334,"/platform/private_msg","upstream_error"),
                                    (300334,"/login.html","login_required"),
                                    (300342,"/docs/login.html","upstream_error")):
            page=SimpleNamespace(url=dm.PAGE,evaluate=AsyncMock(return_value={
                "status":200,"body":json.dumps({"errCode":code,"message":"private"})}))
            async def navigate(_):
                page.url=dm.ORIGIN+redirect
            with patch.object(dm.asyncio,"sleep",side_effect=navigate),self.assertRaises(dm.ReadError) as error:
                asyncio.run(dm.read(page,"get-finder-username",{}))
            info=dm_sync_result(400,json.dumps({"detail":str(error.exception)}))
            self.assertEqual((info["state"],info["business_code"]),(state,code))
            self.assertNotIn("private",str(error.exception))
            page.evaluate.assert_awaited_once()
        self.assertFalse(dm._login_page("https://elsewhere.invalid/login.html"))
        page.url=dm.ORIGIN+"/login.html"
        page.evaluate.reset_mock()
        with self.assertRaisesRegex(dm.ReadError,"logged_out"):
            asyncio.run(dm.read(page,"get-history-msg",{}))
        page.evaluate.assert_not_awaited()

    def test_http_and_business_diagnostics_are_safe_and_scoped(self):
        from mediahub.native_gateway import dm_sync_result
        page=SimpleNamespace(url=dm.PAGE,evaluate=AsyncMock(return_value={"status":400}))
        with self.assertRaises(dm.ReadError) as ctx:
            asyncio.run(dm.read(page,"get-history-msg",{}))
        result=dm_sync_result(400,json.dumps({"detail":str(ctx.exception)}).encode())
        self.assertEqual(result,{"http_status":400,"state":"upstream_error","stage":"get-history-msg","remote_http":400})
        page.evaluate.return_value={"status":200,"body":json.dumps({"data":{"baseResp":{"errCode":-123,"errMsg":"private detail"}}})}
        with self.assertRaises(dm.ReadError) as ctx:
            asyncio.run(dm.read(page,"get-session-info",{}))
        result=dm_sync_result(400,json.dumps({"detail":str(ctx.exception)}).encode())
        self.assertEqual(result["business_code"],-123)
        self.assertEqual(result["stage"],"get-session-info")
        self.assertEqual(result["remote_http"],200)
        self.assertNotIn("private",str(result))
        self.assertNotIn("private",str(ctx.exception))

    def test_http_201_identity_continues_to_history_and_profiles(self):
        now=int(time.time())-5
        payloads=[
            {"data":{"finderUsername":"self"}},
            {"data":{"msg":[{"sessionId":"thread","svrMsgId":"m1","ts":now,
                              "fromUsername":"peer","toUsername":"self",
                              "textMsg":{"content":"hello"}}],"isContinue":False}},
            {"data":{"sessionInfo":[{"sessionId":"thread","username":"peer"}]}}
        ]
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock(),
            evaluate=AsyncMock(side_effect=[{"status":status,"body":json.dumps(body)}
                                            for status,body in zip((201,200,201),payloads)]))
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
        threads,err=asyncio.run(dm.collect(manager,object()))
        self.assertEqual(err,"")
        self.assertEqual(threads[0]["messages"][0]["direction"],"in")
        self.assertEqual(page.evaluate.await_count,3)
        manager.finish_page.assert_awaited_once()

    def test_http_201_does_not_bypass_business_or_schema_errors(self):
        for body,expected in (
            ('{"errCode":123,"errMsg":"forbidden"}',"verification_required:"),
            ('{"data":{}}',"invalid_response:"),
            ('not json',"invalid_response:"),
        ):
            with self.subTest(body=body):
                page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock(),
                    evaluate=AsyncMock(return_value={"status":201,"body":body}))
                manager=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
                threads,err=asyncio.run(dm.collect(manager,object()))
                self.assertEqual(threads,[])
                self.assertTrue(err.startswith(expected),err)
                page.evaluate.assert_awaited_once()
                manager.finish_page.assert_awaited_once()

    def test_native_live_response_requires_real_sender_receiver_and_id(self):
        from mediahub.shipinhao_live import endpoint,verified_threads
        self.assertEqual(endpoint(dm.ORIGIN+dm.PREFIX+"get-new-msg"),"get-new-msg")
        self.assertEqual(endpoint(dm.ORIGIN+dm.PREFIX+"get-history-msg"),"get-history-msg")
        for url in ("https://evil.example"+dm.PREFIX+"get-new-msg",
                    dm.ORIGIN+dm.PREFIX+"send-msg"):
            self.assertIsNone(endpoint(url))
        now=int(time.time())-2
        row={"sessionId":"thread","svrMsgId":9007199254740993,"ts":now,
             "fromUsername":"peer","toUsername":"self","textMsg":{"content":"new"}}
        data={"msg":[row,{**row,"svrMsgId":"out","fromUsername":"self","toUsername":"peer"},
             {**row,"svrMsgId":"wrong","toUsername":"other"},
             {**row,"svrMsgId":"","seq":2},{**row,"svrMsgId":"unknown","fromUsername":""}]}
        threads=verified_threads(data,"self",{"thread":{"username":"peer","nickname":"Customer"}})
        self.assertEqual(len(threads),1)
        self.assertEqual(len(threads[0]["messages"]),1)
        self.assertEqual(threads[0]["messages"][0]["msg_id"],"9007199254740993")
        self.assertEqual(threads[0]["messages"][0]["direction"],"in")
        self.assertEqual(threads[0]["peer_nickname"],"Customer")

    def test_native_observer_persists_only_verified_response_and_stops_on_hold(self):
        from unittest.mock import patch,Mock
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,main_frame=object(),url=dm.PAGE)
            observer=live.Observer(None,identity,page,"self",{})
            response=SimpleNamespace(url=dm.ORIGIN+dm.PREFIX+"get-new-msg",status=201,
                request=SimpleNamespace(method="POST",frame=page.main_frame),
                body=AsyncMock(return_value=json.dumps({"data":{"msg":[{
                    "sessionId":"t","svrMsgId":"m1","ts":int(time.time())-1,
                    "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}]}}).encode()))
            with patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(dm,"persist") as persist:
                observer.on_response(response)
                await observer.pending
                persist.assert_called_once()
                self.assertEqual(persist.call_args.args[0],1)
                self.assertEqual(persist.call_args.args[1][0]["messages"][0]["text"],"hello")
                response.status=429
                with patch.object(live,"record_platform_failure") as failure:
                    observer.on_response(response)
                    observer.on_response(response)
                    failure.assert_called_once_with(identity,status=429)
                self.assertTrue(observer.stop.is_set())
                self.assertEqual(response.body.await_count,1)
        asyncio.run(exercise())

    def test_live_retention_requires_opt_in_and_one_resident_slot(self):
        from unittest.mock import patch,Mock
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(on=Mock(),remove_listener=Mock(),is_closed=lambda:True,url=dm.PAGE)
            with patch.object(live,"enabled",return_value=False):
                self.assertFalse(live.retain(None,identity,page,"self",{}))
            with patch.object(live,"enabled",return_value=True):
                self.assertTrue(live.retain(None,identity,page,"self",{}))
                observer=live._live
                self.assertFalse(live.retain(None,identity,page,"self",{}))
                await observer.task
                self.assertIsNone(live._live)
                self.assertEqual([c.args[0] for c in page.on.call_args_list],["response","requestfailed","crash","close"])
                self.assertEqual(page.remove_listener.call_args_list,page.on.call_args_list)
        asyncio.run(exercise())

    def test_live_status_redacts_and_expires_heartbeat(self):
        import tempfile
        from pathlib import Path
        from mediahub.shipinhao_live import public_status,write_status,status_path
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            write_status(path,{"state":"observing","account_id":7,"heartbeat":100,
                "last_response":95,"last_message":90,"private":"never expose"})
            self.assertEqual(public_status(path,True,now=110),{"state":"observing","limit":1,
                "account_id":7,"heartbeat":100,"last_response":95,"last_message":90})
            self.assertEqual(public_status(path,True,now=146),{"state":"stale","limit":1,
                "account_id":7,"heartbeat":100,"last_response":95,"last_message":90})
            self.assertEqual(public_status(path,False,now=110),{"state":"disabled","limit":1})
            write_status(path,{"state":"stopped","account_id":7,"heartbeat":110,"reason":"platform_error"})
            self.assertEqual(public_status(path,True,now=111)["reason"],"platform_error")
            status_path(path).write_text("invalid",encoding="utf-8")
            self.assertEqual(public_status(path,True,now=111)["state"],"waiting")

    def test_overlapping_native_responses_are_processed_in_order(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,main_frame=object(),url=dm.PAGE)
            observer=live.Observer(None,identity,page,"self",{})
            entered=asyncio.Event()
            release=asyncio.Event()
            def response(name,body):
                return SimpleNamespace(url=dm.ORIGIN+dm.PREFIX+name,status=200,
                    request=SimpleNamespace(method="POST",frame=page.main_frame),
                    body=AsyncMock(return_value=json.dumps({"data":body}).encode()))
            profile=response("get-session-info",{"sessionInfo":[
                {"sessionId":"t","username":"peer","nickname":"Customer"}]})
            async def delayed_profile():
                entered.set()
                await release.wait()
                return json.dumps({"data":{"sessionInfo":[
                    {"sessionId":"t","username":"peer","nickname":"Customer"}]}}).encode()
            profile.body.side_effect=delayed_profile
            def msg(mid):
                return response("get-new-msg",{"msg":[{"sessionId":"t","svrMsgId":mid,
                    "ts":int(time.time())-1,"fromUsername":"peer","toUsername":"self",
                    "textMsg":{"content":mid}}]})
            with patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(dm,"persist") as persist:
                observer.on_response(profile)
                await asyncio.wait_for(entered.wait(),2)
                observer.on_response(msg("first"))
                observer.on_response(msg("second"))
                release.set()
                await asyncio.wait_for(observer.pending,2)
                self.assertEqual([call.args[1][0]["messages"][0]["msg_id"]
                    for call in persist.call_args_list],["first","second"])
                self.assertTrue(all(call.args[1][0]["peer_nickname"]=="Customer"
                    for call in persist.call_args_list))
                self.assertFalse(observer.responses)
        asyncio.run(exercise())

    def test_live_response_overflow_is_bounded_and_stops(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,main_frame=object(),url=dm.PAGE)
            observer=live.Observer(None,identity,page,"self",{})
            response=SimpleNamespace(url=dm.ORIGIN+dm.PREFIX+"get-new-msg",status=200,
                request=SimpleNamespace(method="POST",frame=page.main_frame),
                body=AsyncMock())
            for _ in range(live.MAX_PENDING_RESPONSES+1):
                observer.on_response(response)
            await observer.pending
            self.assertTrue(observer.stop.is_set())
            self.assertEqual(observer.reason,"response_overflow")
            self.assertEqual(len(observer.responses),live.MAX_PENDING_RESPONSES)
            response.body.assert_not_awaited()
        asyncio.run(exercise())

    def test_silent_observer_releases_owned_page_for_guarded_recovery(self):
        from unittest.mock import patch,Mock
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE,
                remove_listener=Mock(),close=AsyncMock())
            manager=SimpleNamespace(lock_for=lambda _:asyncio.Lock(),finish_page=AsyncMock())
            observer=live.Observer(manager,identity,page,"self",{})
            observer.last_native_activity-=live.IDLE_RESPONSE_SECONDS+1
            with patch.object(live,"_live",observer),patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(live,"write_status") as status:
                await asyncio.wait_for(observer.run(),2)
                self.assertIsNone(live._live)
                self.assertEqual(observer.reason,"response_idle")
                manager.finish_page.assert_awaited_once_with(identity,page)
                page.close.assert_not_awaited()
                self.assertEqual(status.call_args.args[1]["state"],"stopped")
        asyncio.run(exercise())

    def test_native_failure_uses_pinned_risk_controller_without_raw_payload(self):
        import sys
        from unittest.mock import Mock,patch
        from mediahub import shipinhao_live as live
        risk=Mock()
        kind=object()
        modules={"app":SimpleNamespace(runtime=SimpleNamespace(engine=SimpleNamespace(risk=risk))),
                 "app.risk":SimpleNamespace(OperationKind=SimpleNamespace(READ_LIGHT=kind))}
        identity=SimpleNamespace(account_id=7)
        with patch.dict(sys.modules,modules):
            live.record_platform_failure(identity,status=429)
            risk.record_failure.assert_called_once_with(7,kind,"视频号原生私信响应异常",status_code=429)
            risk.reset_mock()
            live.record_platform_failure(identity,error="logged_out")
            risk.record_failure.assert_called_once_with(7,kind,"logged_out",status_code=None)

    def test_native_response_rechecks_configuration_and_scope_after_body_read(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            for changed,reason in (("disabled","disabled"),("navigation","navigation"),("guard","guard")):
                identity=SimpleNamespace(account_id=1,platform="shipinhao")
                page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
                observer=live.Observer(None,identity,page,"self",{})
                allowed=True
                configured=True
                async def body():
                    nonlocal allowed,configured
                    if changed=="disabled":
                        configured=False
                    elif changed=="navigation":
                        page.url=dm.ORIGIN+"/platform"
                    else:
                        allowed=False
                    return json.dumps({"data":{"msg":[{
                        "sessionId":"t","svrMsgId":"m1","ts":int(time.time())-1,
                        "fromUsername":"peer","toUsername":"self",
                        "textMsg":{"content":"hello"}}]}}).encode()
                response=SimpleNamespace(body=body)
                with patch.object(live,"enabled",side_effect=lambda:configured),patch.object(
                        live,"account_allowed",side_effect=lambda _:allowed),patch.object(dm,"persist") as persist:
                    await observer.consume("get-new-msg",response)
                    persist.assert_not_called()
                    self.assertTrue(observer.stop.is_set())
                    self.assertEqual(observer.reason,reason)
        asyncio.run(exercise())

    def test_business_auth_error_records_only_confirmed_category(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
            for payload,expected in (({"errCode":123,"message":"login expired"}, "logged_out"),
                                     ({"errCode":456,"message":"forbidden"}, "verification_required"),
                                     ({"errCode":789,"message":"private detail"},None)):
                observer=live.Observer(None,identity,page,"self",{})
                response=SimpleNamespace(body=AsyncMock(return_value=json.dumps(payload).encode()))
                with patch.object(live,"enabled",return_value=True),patch.object(
                        live,"account_allowed",return_value=True),patch.object(
                        live,"record_platform_failure") as failure,patch.object(dm,"persist") as persist:
                    await observer.consume("get-new-msg",response)
                    persist.assert_not_called()
                    self.assertTrue(observer.stop.is_set())
                    if expected:
                        failure.assert_called_once_with(identity,error=expected)
                    else:
                        failure.assert_not_called()
        asyncio.run(exercise())

    def test_bounded_valid_history_can_start_passive_observer_without_advancing_cursor(self):
        from unittest.mock import patch
        now=int(time.time())-5
        row={"sessionId":"t","svrMsgId":"m1","ts":now,
             "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}
        identity=SimpleNamespace(account_id=1,platform="shipinhao")
        for extra,retain_expected in (([],True),([{"sessionId":"invalid"}],False)):
            page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock(),
                evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":data})}
                    for data in [{"finderUsername":"self"},
                        {"msg":[row]+extra,"cookie":"A","isContinue":True},
                        {"msg":[row],"cookie":"A","isContinue":True},
                        {"sessionInfo":[{"sessionId":"t","username":"peer"}]}]]))
            manager=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
            with patch("mediahub.shipinhao_live.retain",return_value=True) as retain:
                threads,err=asyncio.run(dm.collect(manager,identity))
                self.assertEqual(err,"")
                self.assertTrue(threads[0]["collection_limited"])
                self.assertFalse(any(c.args[1]["url"].endswith("get-new-msg") for c in page.evaluate.call_args_list))
                if retain_expected:
                    retain.assert_called_once()
                    manager.finish_page.assert_not_awaited()
                else:
                    retain.assert_not_called()
                    manager.finish_page.assert_awaited_once()

    def test_native_incoming_rejects_conflicting_known_session_peer(self):
        from mediahub.shipinhao_live import verified_threads
        row={"sessionId":"t","svrMsgId":"m1","ts":int(time.time())-1,
             "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}
        self.assertEqual(verified_threads({"msg":[row]},"self",{"t":{"username":"other"}}),[])
        self.assertEqual(verified_threads({"msg":[row]},"self",{})[0]["messages"][0]["direction"],"in")

    def test_guarded_collection_reuses_same_resident_page_without_navigation(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        now=int(time.time())-5
        row={"sessionId":"t","svrMsgId":"m1","ts":now,
             "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao",profile_dir="profile")
            page=SimpleNamespace(url=dm.PAGE,is_closed=lambda:False,goto=AsyncMock(),close=AsyncMock(),
                evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":data})}
                    for data in [{"finderUsername":"self"},{"msg":[row],"isContinue":False},
                                 {"sessionInfo":[{"sessionId":"t","username":"peer"}]}]]))
            manager=SimpleNamespace(new_page=AsyncMock(),finish_page=AsyncMock())
            observer=live.Observer(manager,identity,page,"self",{})
            with patch.object(live,"_live",observer),patch.object(live,"enabled",return_value=True):
                activity=observer.last_native_activity
                threads,err=await dm.collect(manager,identity)
                self.assertEqual(err,"")
                self.assertEqual(threads[0]["messages"][0]["msg_id"],"m1")
                manager.new_page.assert_not_awaited()
                manager.finish_page.assert_not_awaited()
                page.goto.assert_not_awaited()
                self.assertFalse(observer.collecting)
                self.assertFalse(observer.stop.is_set())
                self.assertEqual(observer.last_native_activity,activity)
                self.assertIsNone(observer.last_response)
                self.assertEqual(observer.profiles["t"]["username"],"peer")
                self.assertIsNone(live.borrow(manager,SimpleNamespace(account_id=2,platform="shipinhao",profile_dir="profile")))
        asyncio.run(exercise())

    def test_borrowed_page_identity_change_stops_without_using_history(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao",profile_dir="profile")
            page=SimpleNamespace(url=dm.PAGE,is_closed=lambda:False,goto=AsyncMock(),
                evaluate=AsyncMock(return_value={"status":200,"body":'{"data":{"finderUsername":"other"}}'}))
            manager=SimpleNamespace(new_page=AsyncMock(),finish_page=AsyncMock())
            observer=live.Observer(manager,identity,page,"self",{})
            with patch.object(live,"_live",observer),patch.object(live,"enabled",return_value=True):
                threads,err=await dm.collect(manager,identity)
                self.assertEqual(threads,[])
                self.assertIn("身份已变化",err)
                self.assertTrue(observer.stop.is_set())
                self.assertEqual(observer.reason,"identity_changed")
                self.assertFalse(observer.collecting)
                page.evaluate.assert_awaited_once()
                manager.finish_page.assert_not_awaited()
        asyncio.run(exercise())

    def test_guarded_read_responses_do_not_fake_passive_receive_status(self):
        from mediahub import shipinhao_live as live
        identity=SimpleNamespace(account_id=1,platform="shipinhao")
        page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
        observer=live.Observer(None,identity,page,"self",{})
        observer.collecting=True
        observer.on_response(object())
        self.assertIsNone(observer.pending)
        self.assertFalse(observer.responses)
        self.assertIsNone(observer.last_response)

    def test_incremental_checkpoint_advances_only_after_committed_batch(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao",profile_dir="profile")
            row={"sessionId":"t","svrMsgId":"m1","ts":int(time.time())-5,
                 "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}
            page=SimpleNamespace(url=dm.PAGE,is_closed=lambda:False,goto=AsyncMock(),
                evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":data})}
                    for data in [{"finderUsername":"self"},{"msg":[row],"cookie":"H","isContinue":False},
                        {"msg":[],"cookie":"N","isContinue":False},
                        {"sessionInfo":[{"sessionId":"t","username":"peer"}]},
                        {"finderUsername":"self"},{"msg":[],"cookie":"N2","isContinue":False},
                        {"finderUsername":"self"},{"msg":[],"cookie":"H2","isContinue":False},
                        {"msg":[],"cookie":"N3","isContinue":False}]]))
            manager=SimpleNamespace(new_page=AsyncMock(),finish_page=AsyncMock())
            observer=live.Observer(manager,identity,page,"self",{})
            with patch.object(live,"_live",observer),patch.object(live,"enabled",return_value=True):
                batch,err=await dm.collect(manager,identity)
                self.assertEqual(err,"")
                self.assertIsInstance(batch,dm.CollectionBatch)
                self.assertIsNone(observer.cursor)
                batch.committed(2)
                self.assertIsNone(observer.cursor)
                batch.committed(1)
                self.assertEqual(observer.cursor,"N")
                batch,err=await dm.collect(manager,identity)
                self.assertEqual(err,"")
                self.assertEqual(batch,[])
                self.assertIsInstance(batch,dm.CollectionBatch)
                self.assertEqual(page.evaluate.call_args_list[5].args[1]["payload"],{"cookie":"N"})
                self.assertIsNone(observer.cursor)
                # Simulate failure before commit; next read must use history.
                batch2,err=await dm.collect(manager,identity)
                self.assertEqual(err,"")
                self.assertEqual(page.evaluate.call_args_list[7].args[1]["payload"],{"cookie":""})
                self.assertTrue(page.evaluate.call_args_list[7].args[1]["url"].endswith("get-history-msg"))
                self.assertIsNone(observer.cursor)
                batch2.committed(1)
                self.assertEqual(observer.cursor,"N3")
        asyncio.run(exercise())

    def test_persist_does_not_advance_cursor_when_transaction_fails(self):
        import sys
        from contextlib import nullcontext
        from unittest.mock import Mock,patch
        observer=Mock()
        batch=dm.CollectionBatch([],observer,"opaque",1)
        db=Mock()
        db.get.return_value=SimpleNamespace(platform="shipinhao",status="active")
        modules={"app.db":SimpleNamespace(get_session=lambda:nullcontext(db)),
                 "app.models":SimpleNamespace(DouyinAccount=object(),DmConversation=object(),DmMessage=object()),
                 "sqlmodel":SimpleNamespace(select=Mock())}
        with patch.dict(sys.modules,modules),patch.object(batch,"committed") as commit:
            db.commit.side_effect=RuntimeError("synthetic write failure")
            with self.assertRaises(RuntimeError):
                dm.persist(1,batch)
            commit.assert_not_called()
            db.commit.side_effect=None
            dm.persist(1,batch)
            commit.assert_called_once_with(1)

    def test_rotation_only_after_minimum_lease_and_idle_observer(self):
        from unittest.mock import patch,Mock
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            candidate=SimpleNamespace(account_id=2,platform="shipinhao")
            closed=False
            page=SimpleNamespace(url=dm.PAGE,is_closed=lambda:closed,remove_listener=Mock(),close=AsyncMock())
            async def finish(*args):
                nonlocal closed
                closed=True
            manager=SimpleNamespace(lock_for=lambda _:asyncio.Lock(),finish_page=AsyncMock(side_effect=finish))
            old=live.Observer(manager,identity,page,"self",{})
            with patch.object(live,"_live",old),patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(live,"write_status"):
                old.task=asyncio.create_task(old.run())
                try:
                    self.assertFalse(await live.rotation_ready(manager,candidate))
                    old.started_at-=live.MIN_ROTATION_SECONDS+1
                    self.assertFalse(await live.rotation_ready(manager,identity))
                    self.assertFalse(await live.rotation_ready(object(),candidate))
                    old.collecting=True
                    self.assertFalse(await live.rotation_ready(manager,candidate))
                    old.collecting=False
                    old.responses.append(("get-new-msg",object()))
                    self.assertFalse(await live.rotation_ready(manager,candidate))
                    old.responses.clear()
                    self.assertFalse(old.stop.is_set())
                    self.assertTrue(await live.rotation_ready(manager,candidate))
                    self.assertTrue(closed)
                    self.assertEqual(old.reason,"rotation")
                    self.assertIsNone(live._live)
                    manager.finish_page.assert_awaited_once_with(identity,page)
                finally:
                    old.stop.set()
                    await asyncio.gather(old.task,return_exceptions=True)
        asyncio.run(exercise())

    def test_rotation_refuses_second_observer_before_old_cleanup(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            candidate=SimpleNamespace(account_id=2,platform="shipinhao")
            manager=object()
            page=SimpleNamespace(is_closed=lambda:False)
            old=live.Observer(manager,identity,page,"self",{})
            old.started_at-=live.MIN_ROTATION_SECONDS+1
            old.task=asyncio.create_task(old.stop.wait())
            with patch.object(live,"_live",old),patch.object(live,"enabled",return_value=True):
                self.assertFalse(await live.rotation_ready(manager,candidate))
                self.assertIs(live._live,old)
                self.assertFalse(live.retain(manager,candidate,object(),"other",{}))
                await old.task
        asyncio.run(exercise())

    def test_repeated_empty_message_does_not_erase_known_text(self):
        msg=SimpleNamespace(id=1,direction="in",text="original",msg_type="text",create_time=123)
        row={"direction":"unknown","text":"","msg_type":"nontext","create_time":123}
        self.assertFalse(dm.merge_message(msg,row))
        self.assertEqual((msg.text,msg.msg_type,msg.direction),("original","text","in"))
        self.assertTrue(dm.merge_message(msg,{**row,"text":"recovered","msg_type":"text"}))
        self.assertEqual(msg.text,"recovered")
        self.assertFalse(dm.merge_message(msg,{**row,"text":"recovered","msg_type":"text"}))

    def test_nontext_message_still_has_real_identity_and_is_counted(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
            observer=live.Observer(None,identity,page,"self",{})
            row={"sessionId":"t","svrMsgId":"opaque","ts":int(time.time())-1,
                "fromUsername":"peer","toUsername":"self","unrecognizedMsg":{"data":"private"}}
            response=SimpleNamespace(body=AsyncMock(return_value=json.dumps({"data":{"msg":[row]}}).encode()))
            with patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(
                    dm,"persist",return_value={"added":1}) as persist,patch.object(live,"write_status") as status:
                await observer.consume("get-new-msg",response)
                self.assertEqual(observer.last_nontext_count,1)
                item=persist.call_args.args[1][0]["messages"][0]
                self.assertEqual((item["msg_id"],item["direction"],item["msg_type"],item["text"]),
                                 ("opaque","in","nontext",""))
                self.assertEqual(status.call_args.args[1]["last_nontext_count"],1)
                self.assertNotIn("private",str(status.call_args))
        asyncio.run(exercise())

    def test_existing_message_lookup_is_batched_scoped_and_deterministic(self):
        from unittest.mock import Mock
        class Column:
            def __init__(self,name): self.name=name
            def __eq__(self,value): return (self.name,"eq",value)
            def in_(self,values): return (self.name,"in",values)
        model=SimpleNamespace(**{key:Column(key) for key in
            ("account_id","platform","conv_id","msg_id","id")})
        queries=[]
        class Query:
            def where(self,*filters):
                self.filters=filters
                return self
            def order_by(self,column):
                self.order=column.name
                return self
        first=SimpleNamespace(msg_id="m0",id=1)
        duplicate=SimpleNamespace(msg_id="m0",id=2)
        later=SimpleNamespace(msg_id="m201",id=3)
        def execute(query):
            queries.append(query)
            return SimpleNamespace(all=lambda: [first,duplicate] if len(queries)==1 else [later])
        session=SimpleNamespace(exec=Mock(side_effect=execute))
        rows=[{"msg_id":"m"+str(i)} for i in range(250)]+[{"msg_id":"m0"}]
        result=dm.existing_messages(session,model,lambda _:Query(),7,"thread",rows)
        self.assertEqual(session.exec.call_count,2)
        self.assertIs(result["m0"],first)
        self.assertIs(result["m201"],later)
        for query in queries:
            self.assertEqual(query.filters[:3],(("account_id","eq",7),
                ("platform","eq","shipinhao"),("conv_id","eq","thread")))
            self.assertEqual(query.order,"id")
        self.assertEqual([len(q.filters[3][2]) for q in queries],[200,50])
        self.assertEqual(dm.existing_messages(session,model,lambda _:Query(),7,"thread",[]),{})
        self.assertEqual(session.exec.call_count,2)

    def test_native_network_failure_requires_confirmed_scoped_consecutive_failures(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=7,platform="shipinhao")
            page=SimpleNamespace(url=dm.PAGE,main_frame=object(),is_closed=lambda:False)
            observer=live.Observer(None,identity,page,"self",{})
            request=SimpleNamespace(url=dm.ORIGIN+dm.PREFIX+"get-new-msg",
                method="POST",frame=page.main_frame,failure="net::ERR_INTERNET_DISCONNECTED")
            with patch.object(live,"record_platform_failure") as failure:
                observer.on_request_failed(SimpleNamespace(**{**vars(request),"failure":"net::ERR_ABORTED"}))
                observer.on_request_failed(SimpleNamespace(**{**vars(request),"frame":object()}))
                observer.on_request_failed(SimpleNamespace(**{**vars(request),"url":dm.ORIGIN+"/other"}))
                self.assertEqual(observer.network_failures,0)
                observer.cursor="old-cursor"
                observer.last_full_at=100
                observer.on_request_failed(request)
                self.assertFalse(observer.stop.is_set())
                self.assertIsNone(observer.cursor)
                self.assertIsNone(observer.last_full_at)
                with patch.object(live,"enabled",return_value=True),patch.object(
                        live,"account_allowed",return_value=True),patch.object(live,"write_status"):
                    await observer.consume("get-new-msg",SimpleNamespace(body=AsyncMock(
                        return_value=b'{"data":{"msg":[]}}')))
                self.assertEqual(observer.network_failures,0)
                observer.on_request_failed(request)
                observer.on_request_failed(request)
                observer.on_request_failed(request)
                self.assertTrue(observer.stop.is_set())
                self.assertEqual(observer.reason,"network_error")
                failure.assert_called_once_with(identity,error="network_error:视频号原生私信网络异常")
        asyncio.run(exercise())

    def test_crash_and_local_response_failure_stop_without_false_platform_penalty(self):
        from unittest.mock import patch,Mock
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            page=SimpleNamespace(url=dm.PAGE,is_closed=lambda:False,on=Mock(),remove_listener=Mock())
            observer=live.Observer(None,identity,page,"self",{})
            observer.attach()
            observer.on_crash(page)
            self.assertTrue(observer.stop.is_set())
            self.assertEqual(observer.reason,"page_crashed")
            observer.detach()
            self.assertEqual(page.on.call_args_list,page.remove_listener.call_args_list)
            observer=live.Observer(None,identity,page,"self",{})
            observer.cursor="old"
            observer.last_full_at=100
            with patch.object(live,"record_platform_failure") as failure,patch.object(live,"write_status"):
                observer.on_close(page)
                self.assertTrue(observer.stop.is_set())
                self.assertEqual(observer.reason,"closed")
                self.assertIsNone(observer.cursor)
                self.assertIsNone(observer.last_full_at)
                failure.assert_not_called()
            observer=live.Observer(None,identity,page,"self",{})
            observer.cursor="old"
            observer.last_full_at=100
            with patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(live,"record_platform_failure") as failure:
                await observer.consume("get-new-msg",SimpleNamespace(body=AsyncMock(return_value=b"not json")))
                self.assertTrue(observer.stop.is_set())
                self.assertEqual(observer.reason,"local_read_error")
                self.assertIsNone(observer.cursor)
                self.assertIsNone(observer.last_full_at)
                failure.assert_not_called()
        asyncio.run(exercise())

    def test_missed_native_response_requires_guarded_history_recovery(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            page=SimpleNamespace(url=dm.PAGE,main_frame=object(),is_closed=lambda:False)
            identity=SimpleNamespace(account_id=1,platform="shipinhao")
            request=SimpleNamespace(method="POST",frame=page.main_frame)
            with patch.object(live,"enabled",return_value=True),patch.object(live,"account_allowed",return_value=True),patch.object(live,"write_status"),patch.object(live,"record_platform_failure") as failure:
                for status in (500,502,503):
                    observer=live.Observer(None,identity,page,"self",{})
                    observer.cursor="old"
                    observer.last_full_at=100
                    observer.on_response(SimpleNamespace(url=dm.ORIGIN+dm.PREFIX+"get-new-msg",status=status,request=request))
                    self.assertTrue(observer.stop.is_set())
                    self.assertEqual(observer.reason,"native_http_error")
                    self.assertIsNone(observer.cursor)
                    self.assertIsNone(observer.last_full_at)
                    self.assertIsNone(observer.last_response)
                observer=live.Observer(None,identity,page,"self",{})
                observer.cursor="old"
                observer.last_full_at=100
                await observer.consume("get-new-msg",SimpleNamespace(body=AsyncMock(return_value=b"x"*(dm.MAX_BYTES+1))))
                self.assertTrue(observer.stop.is_set())
                self.assertEqual(observer.reason,"native_oversized")
                self.assertIsNone(observer.cursor)
                self.assertIsNone(observer.last_full_at)
                self.assertIsNone(observer.last_response)
                failure.assert_not_called()
        asyncio.run(exercise())


class ChannelsAuthClassificationTest(unittest.TestCase):
    def test_unknown_auth_error_is_not_confirmed_logout(self):
        from mediahub.shipinhao_dm import ReadError,unwrap
        for message,category in (("login expired","logged_out"),("login verification required","verification_required"),
                                 ("authentication service error","upstream_error"),("temporary network failure","upstream_error")):
            with self.subTest(message=message),self.assertRaisesRegex(ReadError,category+":"):
                unwrap({"errCode":123,"message":message})


class PassiveChannelsAdmissionTests(unittest.TestCase):
    def test_passive_receive_survives_local_read_cadence(self):
        from unittest.mock import Mock
        from mediahub.shipinhao_live import passive_decision
        for signal in ("kind_gap","operation_pacing"):
            with self.subTest(signal=signal):
                risk=Mock()
                allowed=SimpleNamespace(allowed=True,signal="")
                risk.preflight.side_effect=[SimpleNamespace(allowed=False,signal=signal),allowed]
                self.assertIs(passive_decision(risk,7,"read_light"),allowed)
                normal,adjacent=risk.preflight.call_args_list
                self.assertEqual(normal.args,(7,"read_light"))
                self.assertNotIn("interactive_read",normal.kwargs)
                self.assertEqual(adjacent.kwargs,{"now":normal.kwargs["now"],"interactive_read":True})

    def test_hard_guards_never_get_an_adjacent_read_exception(self):
        from unittest.mock import Mock
        from mediahub.shipinhao_live import passive_decision
        for signal in ("auth_required","proxy_unavailable","manual_review_required",
                       "network_backoff","cooldown","probe_gap","quiet_hours","session_rest","unknown"):
            with self.subTest(signal=signal):
                denied=SimpleNamespace(allowed=False,signal=signal)
                risk=Mock()
                risk.preflight.return_value=denied
                self.assertIs(passive_decision(risk,7,"read_light"),denied)
                self.assertEqual(risk.preflight.call_count,1)

    def test_session_rest_hidden_behind_local_cadence_still_blocks(self):
        from unittest.mock import Mock
        from mediahub.shipinhao_live import passive_decision
        risk=Mock()
        rest=SimpleNamespace(allowed=False,signal="session_rest")
        risk.preflight.side_effect=[SimpleNamespace(allowed=False,signal="kind_gap"),rest]
        self.assertIs(passive_decision(risk,7,"read_light"),rest)
        self.assertEqual(risk.preflight.call_count,2)

    def test_already_allowed_passive_read_needs_no_second_check(self):
        from unittest.mock import Mock
        from mediahub.shipinhao_live import passive_decision
        risk=Mock()
        decision=SimpleNamespace(allowed=True,signal="")
        risk.preflight.return_value=decision
        self.assertIs(passive_decision(risk,7,"read_light"),decision)
        self.assertEqual(risk.preflight.call_count,1)


class ChannelsGreetingTests(unittest.TestCase):
    def test_explicit_greeting_and_unknown_numeric_type_keep_identity(self):
        from mediahub.shipinhao_live import verified_threads,message_type
        now=int(time.time())-1
        base={"sessionId":"t","ts":now,"fromUsername":"peer","toUsername":"self"}
        greeting={**base,"svrMsgId":"g","greetingMsg":{}}
        unknown={**base,"svrMsgId":"u","msgType":17}
        text={**base,"svrMsgId":"t","textMsg":{"content":"打招呼"}}
        rows=verified_threads({"msg":[greeting,unknown,text]},"self",{})[0]["messages"]
        by_id={r["msg_id"]:r for r in rows}
        self.assertEqual((by_id["g"]["text"],by_id["g"]["msg_type"]),("[打招呼]","greeting"))
        self.assertEqual((by_id["u"]["text"],by_id["u"]["msg_type"]),("","nontext"))
        self.assertEqual(by_id["t"]["msg_type"],"text")
        self.assertEqual(message_type(unknown),"nontext/type:17")
        self.assertEqual(message_type({**unknown,"msgType":"secret customer text"}),"nontext")
        self.assertEqual(dm.message_content({**greeting,"greetingMsg":{"content":"你好"}}),("你好","greeting"))
        mixed={**base,"svrMsgId":"mixed","msgType":"greeting","textMsg":{"content":"你好，想咨询"}}
        self.assertEqual(dm.message_content(mixed),("你好，想咨询","greeting"))
        self.assertEqual(message_type(mixed),"greeting")
        self.assertEqual(dm.message_content({**mixed,"greetingMsg":{"content":"问候正文"}}),("问候正文","greeting"))
        normalized=verified_threads({"msg":[mixed]},"self",{})[0]["messages"][0]
        self.assertEqual((normalized["text"],normalized["msg_type"]),("你好，想咨询","greeting"))
        self.assertEqual(dm.message_content({**base,"msgType":17,"textMsg":{"content":"实际文字"}}),("实际文字","text"))

    def test_greeting_placeholder_cannot_overwrite_existing_body(self):
        now=int(time.time())-1
        base={"sessionId":"t","svrMsgId":"m","ts":now,"fromUsername":"peer","toUsername":"self"}
        text={**base,"textMsg":{"content":"真实正文"}}
        greeting={**base,"greetingMsg":{}}
        self.assertEqual(dm.normalize([text,greeting],{},"self")[0]["messages"][0]["text"],"真实正文")
        self.assertEqual(dm.normalize([greeting,text],{},"self")[0]["messages"][0]["text"],"真实正文")
        msg=SimpleNamespace(id=1,direction="in",text="真实正文",msg_type="text",create_time=now)
        self.assertFalse(dm.merge_message(msg,dm.normalize([greeting],{},"self")[0]["messages"][0]))

    def test_native_diagnostic_survives_empty_poll_and_excludes_wrong_recipient(self):
        from unittest.mock import Mock,patch
        from mediahub import shipinhao_live as live
        async def exercise():
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
            observer=live.Observer(None,SimpleNamespace(account_id=1),page,"self",{})
            base={"sessionId":"t","ts":int(time.time())-1,"fromUsername":"peer","toUsername":"self"}
            def response(data):
                return SimpleNamespace(body=AsyncMock(return_value=json.dumps({"data":data}).encode()))
            with patch.object(live,"enabled",return_value=True),patch.object(live,"account_allowed",return_value=True),patch.object(
                    dm,"persist",return_value={"added":1}) as persist,patch.object(live,"write_status"):
                await observer.consume("get-session-info",response({"sessionInfo":[]}))
                self.assertIsNotNone(observer.last_session_response)
                self.assertIsNone(observer.last_response)
                await observer.consume("get-new-msg",response({"msg":[
                    {**base,"svrMsgId":"g","greetingMsg":{}},
                    {**base,"svrMsgId":"unknown","msgType":17},
                    {**base,"svrMsgId":"wrong","toUsername":"another","msgType":88}]}))
                self.assertEqual(observer.last_message_types,["greeting","nontext/type:17"])
                stamp=observer.last_message_types_at
                await observer.consume("get-new-msg",response({"msg":[]}))
                self.assertEqual(observer.last_message_types,["greeting","nontext/type:17"])
                self.assertEqual(observer.last_message_types_at,stamp)
                persist.assert_called_once()
        asyncio.run(exercise())

    def test_status_exposes_only_bounded_classifications(self):
        import tempfile
        from pathlib import Path
        from mediahub.shipinhao_live import write_status,public_status
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"queue.db"
            write_status(path,{"state":"observing","account_id":1,"heartbeat":100,
                "last_session_response":98,"last_message_types_at":99,
                "last_message_types":["greeting","nontext/type:17","private","nontext/type:99999"]})
            status=public_status(path,True,now=101)
            self.assertEqual(status["last_message_types"],["greeting","nontext/type:17"])
            self.assertEqual(status["last_session_response"],98)
            self.assertEqual(status["last_message_types_at"],99)


class ChannelsPartialProfileRecoveryTests(unittest.TestCase):
    def test_valid_message_survives_successful_but_missing_profile_schema(self):
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock())
        row={"sessionId":"t","svrMsgId":"m","ts":int(time.time())-1,
             "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}
        page.evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":d})}
            for d in ({"finderUsername":"self"},{"msg":[row],"isContinue":False},{})])
        manager=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
        threads,err=asyncio.run(dm.collect(manager,object()))
        self.assertEqual(err,"")
        self.assertEqual(threads[0]["messages"][0]["text"],"hello")
        self.assertTrue(threads[0]["collection_limited"])

    def test_profile_permission_failure_is_not_hidden(self):
        page=SimpleNamespace(url=dm.PAGE,goto=AsyncMock(),close=AsyncMock())
        row={"sessionId":"t","svrMsgId":"m","ts":int(time.time())-1,
             "fromUsername":"peer","toUsername":"self","textMsg":{"content":"hello"}}
        page.evaluate=AsyncMock(side_effect=[{"status":200,"body":json.dumps({"data":d})}
            for d in ({"finderUsername":"self"},{"msg":[row],"isContinue":False})]+[{"status":403}])
        threads,err=asyncio.run(dm.collect(SimpleNamespace(new_page=AsyncMock(return_value=page),
            finish_page=AsyncMock()),object()))
        self.assertEqual(threads,[])
        self.assertTrue(err.startswith("verification_required:"))

    def test_missing_recipient_requires_verified_existing_peer(self):
        from mediahub.shipinhao_live import verified_threads
        row={"sessionId":"t","svrMsgId":"g","ts":int(time.time())-1,
             "fromUsername":"peer","greetingMsg":{}}
        self.assertEqual(verified_threads({"msg":[row]},"self",{}),[])
        profile={"t":{"username":"peer"}}
        messages=verified_threads({"msg":[row]},"self",profile)[0]["messages"]
        self.assertEqual((messages[0]["direction"],messages[0]["text"]),("in","[打招呼]"))
        self.assertEqual(verified_threads({"msg":[{**row,"toUsername":"other"}]},"self",profile),[])


class ChannelsNativeHistoryTests(unittest.TestCase):
    def test_page_native_history_is_received_without_faking_incremental_health(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
            observer=live.Observer(None,SimpleNamespace(account_id=1),page,"self",{})
            initial=observer.last_native_activity
            base={"sessionId":"t","ts":int(time.time())-1,"fromUsername":"peer","toUsername":"self"}
            rows=[{**base,"svrMsgId":"g","greetingMsg":{}},
                  {**base,"svrMsgId":"wrong","toUsername":"another","textMsg":{"content":"wrong"}}]
            response=SimpleNamespace(body=AsyncMock(return_value=json.dumps({"data":{"msg":rows}}).encode()))
            with patch.object(live,"enabled",return_value=True),patch.object(live,"account_allowed",return_value=True),patch.object(
                    dm,"persist",return_value={"added":1}) as persist,patch.object(live,"write_status"):
                await observer.consume("get-history-msg",response)
                persist.assert_called_once()
                messages=persist.call_args.args[1][0]["messages"]
                self.assertEqual([m["msg_id"] for m in messages],["g"])
                self.assertIsNotNone(observer.last_history_response)
                self.assertIsNone(observer.last_response)
                self.assertEqual(observer.last_native_activity,initial)
                self.assertEqual(observer.last_message_types,["greeting"])
        asyncio.run(exercise())


class ChannelsNativeCoverageTests(unittest.TestCase):
    def test_unrecognized_and_unverified_responses_are_distinguished(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
            observer=live.Observer(None,SimpleNamespace(account_id=1),page,"self",{})
            observer.cursor="opaque"
            observer.last_full_at=1
            initial=observer.last_native_activity
            def response(data):
                return SimpleNamespace(body=AsyncMock(return_value=json.dumps({"data":data}).encode()))
            with patch.object(live,"enabled",return_value=True),patch.object(live,"account_allowed",return_value=True),patch.object(
                    dm,"persist",return_value={"added":1}) as persist,patch.object(live,"write_status"):
                await observer.consume("get-new-msg",response({"unrecognized":[]}))
                self.assertEqual(observer.native_schema,"missing_msg_list")
                self.assertIsNone(observer.last_response)
                self.assertIsNone(observer.cursor)
                self.assertEqual(observer.last_native_activity,initial)
                row={"sessionId":"t","svrMsgId":"g","ts":int(time.time())-1,
                     "fromUsername":"peer","toUsername":"someone_else","greetingMsg":{}}
                await observer.consume("get-new-msg",response({"msg":[row]}))
                self.assertEqual(observer.native_schema,"valid_msg_list")
                self.assertEqual((observer.last_native_row_count,observer.last_native_verified_count),(1,0))
                self.assertIsNone(observer.last_message)
                persist.assert_not_called()
                await observer.consume("get-new-msg",response({"msg":[]}))
                self.assertEqual((observer.last_native_row_count,observer.last_native_verified_count),(1,0))
                await observer.consume("get-new-msg",response({"msg":[{**row,"toUsername":"self"}]}))
                self.assertEqual((observer.last_native_row_count,observer.last_native_verified_count),(1,1))
                persist.assert_called_once()
                self.assertIsNotNone(observer.last_message)
        asyncio.run(exercise())


class ChannelsSessionIdentityRaceTests(unittest.TestCase):
    def test_message_waits_for_session_profile_then_is_persisted_once(self):
        from unittest.mock import patch
        from mediahub import shipinhao_live as live
        async def exercise():
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
            identity=SimpleNamespace(account_id=7,platform="shipinhao")
            observer=live.Observer(None,identity,page,"self",{})
            def response(data):
                return SimpleNamespace(body=AsyncMock(return_value=json.dumps({"data":data}).encode()))
            row={"sessionId":"thread","svrMsgId":"late-peer","ts":int(time.time())-1,
                 "fromUsername":"peer","textMsg":{"content":"打招呼后发来的消息"}}
            with patch.object(live,"enabled",return_value=True),patch.object(live,"account_allowed",return_value=True),patch.object(
                    dm,"persist",return_value={"added":1}) as persist,patch.object(live,"write_status"):
                await observer.consume("get-new-msg",response({"msg":[row]}))
                self.assertEqual(observer.last_identity_pending,1)
                persist.assert_not_called()
                # A duplicate native response must not grow the pending queue.
                await observer.consume("get-new-msg",response({"msg":[row]}))
                self.assertEqual(observer.last_identity_pending,1)
                persist.assert_not_called()
                await observer.consume("get-session-info",response({"sessionInfo":[
                    {"sessionId":"thread","username":"peer","nickname":"Customer"}]}))
                persist.assert_called_once()
                message=persist.call_args.args[1][0]["messages"][0]
                self.assertEqual(message["msg_id"],"late-peer")
                self.assertEqual(message["direction"],"in")
                self.assertEqual(message["text"],"打招呼后发来的消息")
                self.assertEqual(observer.last_identity_pending,0)
                self.assertEqual(observer.last_identity_resolved,1)
                self.assertIsNotNone(observer.last_message)
        asyncio.run(exercise())

    def test_unresolved_identity_is_bounded_and_explicit_mismatch_is_not_buffered(self):
        from mediahub import shipinhao_live as live
        page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
        observer=live.Observer(None,SimpleNamespace(account_id=7,platform="shipinhao"),page,"self",{})
        now=int(time.time())-1
        observer.profiles={"wrong-thread":{"username":"someone-else"}}
        rows=[{"sessionId":"wrong-thread","svrMsgId":"m0","ts":now,"fromUsername":"peer"}]
        rows.extend({"sessionId":"pending","svrMsgId":str(i),"ts":now,"fromUsername":"peer"}
                    for i in range(live.MAX_PENDING_IDENTITY_ROWS+2))
        observer.queue_pending_identity(rows)
        self.assertEqual(observer.last_identity_pending,live.MAX_PENDING_IDENTITY_ROWS)
        self.assertGreaterEqual(observer.last_identity_rejected,3)
        observer.pending_identity_rows[0]=(0,observer.pending_identity_rows[0][1])
        observer.prune_pending_identity()
        self.assertEqual(observer.last_identity_expired,1)

    def test_guarded_reconciliation_drains_pending_without_native_session_response(self):
        from unittest.mock import patch, Mock
        from mediahub import shipinhao_live as live
        async def exercise():
            identity=SimpleNamespace(account_id=7,platform="shipinhao")
            page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE,
                remove_listener=Mock(),close=AsyncMock())
            manager=SimpleNamespace(lock_for=lambda _:asyncio.Lock(),finish_page=AsyncMock())
            observer=live.Observer(manager,identity,page,"self",{})
            row={"sessionId":"thread","svrMsgId":"m1","ts":int(time.time())-1,
                 "fromUsername":"peer","textMsg":{"content":"new message"}}
            observer.queue_pending_identity([row])
            observer.collecting=True
            live.release_borrow(observer,success=True,self_uid="self",
                profiles={"thread":{"username":"peer","nickname":"Customer"}})
            self.assertEqual(observer.last_identity_pending,1)
            def persisted(*args):
                observer.stop.set()
                return {"added":1}
            with patch.object(live,"enabled",return_value=True),patch.object(
                    live,"account_allowed",return_value=True),patch.object(
                    dm,"persist",side_effect=persisted) as persist,patch.object(live,"write_status"):
                await asyncio.wait_for(observer.run(),2)
                persist.assert_called_once()
                self.assertEqual(persist.call_args.args[1][0]["messages"][0]["msg_id"],"m1")
                self.assertEqual(observer.last_identity_pending,0)
                self.assertEqual(observer.last_identity_resolved,1)
                self.assertIsNone(observer.last_session_response)
                self.assertIsNone(observer.last_response)
        asyncio.run(exercise())

    def test_pending_reconciliation_requires_real_message_id(self):
        from mediahub import shipinhao_live as live
        page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
        observer=live.Observer(None,SimpleNamespace(account_id=7),page,"self",{})
        observer.queue_pending_identity([{"sessionId":"thread","seq":"123",
            "ts":int(time.time())-1,"fromUsername":"peer"}])
        self.assertEqual(observer.last_identity_pending,0)

    def test_pending_duplicate_enriches_body_and_keeps_original_expiry(self):
        from mediahub import shipinhao_live as live
        page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
        observer=live.Observer(None,SimpleNamespace(account_id=7),page,"self",{})
        row={"sessionId":"thread","svrMsgId":"m1","ts":int(time.time())-1,
             "fromUsername":"peer","msgType":3}
        observer.queue_pending_identity([row])
        expires=observer.pending_identity_rows[0][0]
        observer.queue_pending_identity([{**row,"messageType":"greeting"}])
        self.assertEqual(dm.message_content(observer.pending_identity_rows[0][1]),(dm.GREETING_MARKER,"greeting"))
        observer.queue_pending_identity([{**row,"textMsg":{"content":"hello"}}])
        observer.queue_pending_identity([{**row,"fromUsername":"other","textMsg":{"content":"wrong"}}])
        self.assertEqual(len(observer.pending_identity_rows),1)
        self.assertEqual(observer.pending_identity_rows[0][0],expires)
        self.assertEqual(dm.message_content(observer.pending_identity_rows[0][1]),("hello","text"))

    def test_pending_identity_expiry_invalidates_incremental_checkpoint(self):
        from mediahub import shipinhao_live as live
        page=SimpleNamespace(is_closed=lambda:False,url=dm.PAGE)
        observer=live.Observer(None,SimpleNamespace(account_id=7),page,"self",{})
        observer.cursor="cursor"
        observer.last_full_at=1
        observer.queue_pending_identity([{"sessionId":"thread","svrMsgId":"m1",
            "ts":int(time.time())-1,"fromUsername":"peer"}])
        observer.prune_pending_identity(observer.pending_identity_rows[0][0]+1)
        self.assertEqual(observer.last_identity_expired,1)
        self.assertIsNone(observer.cursor)
        self.assertIsNone(observer.last_full_at)
