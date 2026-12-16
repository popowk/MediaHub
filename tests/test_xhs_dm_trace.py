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
