import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from mediahub import xhs_dm_trace as trace

class XhsDmTraceTest(unittest.TestCase):
    def setUp(self):
        trace._recent.clear()

    def test_state_and_result_relay_are_content_free(self):
        buf=io.StringIO()
        with redirect_stdout(buf):
            trace.emit(5,"signal","websocket_message")
            trace.emit(5,"signal","chat_badge_rise")
            trace.emit(5,"queued","push")
            trace.emit_result(5,"push",deferred_reason="network_backoff")
            trace.emit_result(5,"push",error="PRIVATE EXCEPTION")
            trace.emit_result(5,"push",{"ok":True,"events":[{"type":"message","body":"PRIVATE BODY","peer_uid":"PRIVATE ID"},{"type":"unread"}]})
            trace.emit_result(5,"scheduled",{"ok":True,"events":[]})
        logger=Mock()
        for line in buf.getvalue().splitlines():
            self.assertTrue(trace.relay(logger,line))
        raw="".join(x.args[1] for x in logger.info.call_args_list)
        self.assertNotIn("PRIVATE",buf.getvalue()+raw)
        states=[json.loads(x.args[1]) for x in logger.info.call_args_list]
        self.assertEqual([x["native_phase"] for x in states],["signal","signal","queued","deferred","failed","received","no_new_messages"])
        self.assertEqual(states[3]["defer_reason"],"network_backoff")
        self.assertEqual(states[5]["events"],1)
        self.assertTrue(all(x["task"]=="dm_realtime" and x["platform"]=="xhs" for x in states))

    def test_throttles_by_phase_and_account_without_wrong_suppression(self):
        buf=io.StringIO()
        with redirect_stdout(buf), patch.object(trace.time,"monotonic",side_effect=[0,1,1,2,29,30]):
            trace.emit(5,"signal","unread_map_rise")
            trace.emit(5,"signal","unread_map_rise")
            trace.emit(6,"signal","unread_map_rise")
            trace.emit(5,"queued","push")
            trace.emit(5,"signal","unread_map_rise")
            trace.emit(5,"signal","unread_map_rise")
        self.assertEqual(len(buf.getvalue().splitlines()),4)

    def test_rejects_unknown_codes_or_fields_and_raw_payloads(self):
        log=Mock()
        for data in (
            {"account_id":5,"native_phase":"signal","native_reason":"https://example.com"},
            {"account_id":5,"native_phase":"queued","native_trigger":"push","body":"private"},
            {"account_id":True,"native_phase":"queued","native_trigger":"push"},
            {"account_id":5,"native_phase":"received","native_trigger":"push","events":True},
            {"account_id":5,"native_phase":"deferred","native_trigger":"push","defer_reason":"private"},
        ):
            self.assertFalse(trace.relay(log,trace.PREFIX+json.dumps(data)))
        log.info.assert_not_called()

    def test_read_gaps_and_real_receipts_survive_filter_but_idle_is_not_an_issue(self):
        from mediahub.logs import log_issue_summary
        buf=io.StringIO()
        base={"ok":True,"events":[],"dm_histories":0,"dm_failed":0,"dm_partial":0,
              "body":"PRIVATE","peer_uid":"PRIVATE"}
        with redirect_stdout(buf):
            for status in ("observed","refreshed","cooldown","guarded","unconfirmed"):
                trace.emit_result(5,"push",{**base,"dm_list":status})
            trace.emit_result(5,"scheduled",base)
            trace.emit_result(5,"manual",{**base,"dm_histories":1,"dm_failed":1})
            trace.emit_result(5,"push",{**base,"dm_list":"observed","dm_histories":1,"dm_partial":1,
                                        "events":[{"type":"message","text":"PRIVATE"}]})
        logger=Mock()
        for line in buf.getvalue().splitlines():
            self.assertTrue(trace.relay(logger,line))
        lines=["2026-12-17 14:14:47,348 INFO detail "+call.args[1] for call in logger.info.call_args_list]
        self.assertNotIn("PRIVATE",buf.getvalue()+"".join(lines))
        self.assertEqual([json.loads(call.args[1])["native_phase"] for call in logger.info.call_args_list],
                         ["no_new_messages","no_new_messages","unconfirmed","unconfirmed","unconfirmed",
                          "no_new_messages","unconfirmed","received"])
        self.assertEqual(log_issue_summary(lines[:4]+[lines[5]])["issue_groups"],0)
        self.assertEqual({item["reason"] for item in log_issue_summary(lines)["issues"]},{
            "私信会话已变化，历史读取失败","私信历史未覆盖会话最新消息","私信唤醒后未确认最新会话列表"})
        for bad in ({"dm_failed":True},{"dm_partial":2},{"dm_histories":-1},{"dm_list":"SECRET"}):
            payload={"account_id":5,"native_phase":"unconfirmed","native_trigger":"push",
                     "dm_histories":1,"dm_partial":0,"dm_failed":0,**bad}
            self.assertFalse(trace.relay(logger,trace.PREFIX+json.dumps(payload)))


class XhsPushGuardTest(unittest.IsolatedAsyncioTestCase):
    async def test_respects_account_state_and_late_list_during_readiness_check(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from mediahub.xhs_realtime_patch import PushListCheck
        url="https://www.xiaohongshu.com/chat"
        for case in ("wall","route","disabled","logout","swapped","auto_reply","timeout","late"):
            page=SimpleNamespace(url=url,evaluate=AsyncMock(return_value=True),goto=AsyncMock())
            engine=SimpleNamespace(xhs_dm_monitor_enabled=True,xhs_dm_realtime_enabled=True,
                                   xhs_dm_auto_reply_enabled=False)
            obj=SimpleNamespace(cfg=SimpleNamespace(engine=engine),_observer_pages={1:page},
                                _dm_refresh_at={},_logged_out_suspended=lambda _:case=="logout")
            captured=[]
            if case=="wall":
                page.evaluate.return_value=False
            elif case=="route":
                page.url="https://www.xiaohongshu.com/verify"
            elif case=="disabled":
                engine.xhs_dm_realtime_enabled=False
            elif case=="swapped":
                obj._observer_pages[1]=object()
            elif case=="auto_reply":
                engine.xhs_dm_auto_reply_enabled=True
            elif case=="timeout":
                page.evaluate.side_effect=asyncio.TimeoutError()
            elif case=="late":
                def late(_):
                    captured.append({"data":{"chats":[]}})
                    return True
                page.evaluate.side_effect=late
            check=PushListCheck(obj,1)
            await check.reconcile(page,{},captured,asyncio.Event(),url)
            page.goto.assert_not_awaited()
            self.assertEqual(check.status,"observed" if case=="late" else "guarded")
            self.assertFalse(obj._dm_refresh_at)
