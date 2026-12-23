from datetime import datetime, timezone
from pathlib import Path
import json
import io
import time
from urllib.error import HTTPError
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from mediahub.ai import ModelConfig, evidence, generate
from mediahub.metrics import Store
from mediahub.report import build_report


class AIReportTest(unittest.TestCase):
    def test_aggregate_only_and_explicit_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "metrics.db")
            a = datetime(2026, 12, 1, tzinfo=timezone.utc)
            b = datetime(2026, 12, 2, tzinfo=timezone.utc)
            store.observe("douyin", "private-account", "private-video", a, {"plays": 10}, "source")
            store.observe("douyin", "private-account", "private-video", b, {"plays": 30}, "source")
            r = build_report(store, a, b)
            self.assertNotIn("private-", json.dumps(evidence(r)))
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"message": {"content": "运营报告"}}]
            }).encode()
            with patch("mediahub.ai.build_opener") as opener:
                opener.return_value.open.return_value = response
                self.assertEqual(generate(r, ModelConfig("http://127.0.0.1:1234/v1","local")), "运营报告")
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "http://127.0.0.1:1234/v1/chat/completions")
                self.assertNotIn(b"private-", req.data)
                self.assertEqual(generate(r,ModelConfig("http://127.0.0.1:1234/v1","local"),stream=False),"运营报告")
                fallback=opener.return_value.open.call_args.args[0]
                self.assertFalse(json.loads(fallback.data)["stream"])
                self.assertEqual(fallback.get_header("Accept"),"application/json")
                self.assertNotIn("reasoning_effort",json.loads(req.data))
                generate(r, ModelConfig("http://127.0.0.1:1234/v1","local","", "high","action"))
                payload=json.loads(opener.return_value.open.call_args.args[0].data)
                self.assertEqual(payload["reasoning_effort"],"high")
                self.assertIn("优先级",payload["messages"][0]["content"])
                with self.assertRaises(ValueError):
                    generate(r, ModelConfig("http://127.0.0.1:1234/v1","local","","invalid"))

    def test_single_snapshot_allows_cumulative_analysis_without_fabricating_growth(self):
        from mediahub.report import build_comparison
        from mediahub.ai import has_report_metrics
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"metrics.db")
            start=datetime(2026,12,7,tzinfo=timezone.utc)
            end=datetime(2026,12,10,tzinfo=timezone.utc)
            store.observe("douyin","private-account","private-work",end,{"plays":123},"official")
            report=build_comparison(store,start,end,weekly_now=end)
            self.assertTrue(has_report_metrics(report))
            self.assertEqual(report["totals"]["plays"]["end"],123)
            self.assertIsNone(report["totals"]["plays"]["delta"])
            response=MagicMock()
            response.__enter__.return_value.read.return_value=json.dumps({
                "choices":[{"message":{"content":"累计播放123，周增量未知。"}}]}).encode()
            with patch("mediahub.ai.build_opener") as opener:
                opener.return_value.open.return_value=response
                result=generate(report,ModelConfig("http://127.0.0.1:1234/v1","local"))
                self.assertIn("周增量未知",result)
                payload=json.loads(opener.return_value.open.call_args.args[0].data)
                data=json.loads(payload["messages"][1]["content"])
                self.assertIsNone(data["weekly"]["previous"]["totals"]["plays"]["end"])
                self.assertEqual(data["weekly"]["current"]["totals"]["plays"]["end"],123)
                self.assertNotIn("private-account",json.dumps(data))
                self.assertNotIn("private-work",json.dumps(data))
            empty=build_report(store,start,end,"xhs")
            self.assertFalse(has_report_metrics(empty))
            with self.assertRaisesRegex(ValueError,"no valid observations available"):
                generate(empty,ModelConfig("http://127.0.0.1:1234/v1","local"))

    def test_insecure_remote_rejected(self):
        with self.assertRaises(ValueError):
            ModelConfig("http://example.com/v1", "model").endpoint()
        self.assertEqual(ModelConfig("https://example.com/v1", "model").endpoint(),
                         "https://example.com/v1/chat/completions")

    def test_streaming_report_and_incomplete_stream(self):
        from mediahub.ai import stream_report
        def stream(*events):
            return io.BytesIO(b"".join(b"data: "+json.dumps(e,ensure_ascii=False).encode()+b"\n\n" for e in events))
        def delta(**d):
            return {"choices":[{"index":0,"delta":d,"finish_reason":None}]}
        complete=stream(delta(reasoning_content="private reasoning"),delta(content="运营"),delta(content="报告"),
                        {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})
        self.assertEqual(stream_report(complete,time.monotonic()),"运营报告")
        with self.assertRaisesRegex(ValueError,"AI stream incomplete"):
            stream_report(stream(delta(content="partial")),time.monotonic())
        with self.assertRaisesRegex(ValueError,"AI report was truncated"):
            stream_report(stream(delta(content="partial"),{"choices":[{"finish_reason":"length","delta":{}}]}),time.monotonic())

    def test_json_envelope_with_stream_headers_and_transport_cutoff(self):
        from http.client import IncompleteRead
        from mediahub.ai import stream_report
        response=io.BytesIO(b'{"choices":[{"message":{"content":"complete"},"finish_reason":"stop"}]}')
        self.assertEqual(stream_report(response,time.monotonic()),"complete")
        for finish in (None,"tool_calls"):
            envelope={"choices":[{"message":{"content":"partial"},"finish_reason":finish}]}
            with self.assertRaisesRegex(ValueError,"AI stream incomplete"):
                stream_report(io.BytesIO(json.dumps(envelope).encode()),time.monotonic())
        for cutoff in (b'data: {"choices":',b'{"choices":'):
            with self.assertRaisesRegex(ValueError,"AI stream incomplete"):
                stream_report(io.BytesIO(cutoff),time.monotonic())
        stream=MagicMock()
        stream.readline.side_effect=[b'data: {"choices":[{"delta":{"content":"partial"}}]}\n',b'\n',
                                     IncompleteRead(b"private fragment")]
        with self.assertRaisesRegex(ValueError,"AI stream incomplete"):
            stream_report(stream,time.monotonic())

    def test_stream_request_and_no_automatic_retry_on_524(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            a=datetime(2026,12,1,tzinfo=timezone.utc)
            b=datetime(2026,12,2,tzinfo=timezone.utc)
            store.observe("douyin","a","w",b,{"plays":20},"official")
            report=build_report(store,a,b)
            model=ModelConfig("https://example.com/v1","local")
            response=MagicMock()
            body=response.__enter__.return_value
            body.headers={"Content-Type":"text/event-stream; charset=utf-8"}
            body.readline.side_effect=[
                b'data: {"choices":[{"delta":{"content":"OK"}}]}\n',b'\n',
                b'data: [DONE]\n',b'\n',
            ]
            with patch("mediahub.ai.build_opener") as opener:
                call=opener.return_value.open
                call.return_value=response
                self.assertEqual(generate(report,model),"OK")
                self.assertTrue(json.loads(call.call_args.args[0].data)["stream"])
                self.assertEqual(call.call_args.kwargs["timeout"],180)
                call.reset_mock()
                call.side_effect=HTTPError(model.endpoint(),524,"timeout",{},None)
                with self.assertRaises(HTTPError):
                    generate(report,model)
                call.assert_called_once()

    def test_large_evidence_keeps_complete_aggregate_and_weekly_totals(self):
        from mediahub.ai import compact_evidence,MAX_EVIDENCE
        from mediahub.report import build_comparison
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            a=datetime(2026,12,7,tzinfo=timezone.utc)
            b=datetime(2026,12,10,tzinfo=timezone.utc)
            for i in range(60):
                store.observe("douyin",str(i),"w",a,{"plays":i+10},"official")
                store.observe("douyin",str(i),"w",b,{"plays":i+20},"official")
            report=build_comparison(store,a,b,weekly_now=b)
            encoded=compact_evidence(report)
            payload=json.loads(encoded)
            self.assertLessEqual(len(encoded.encode()),MAX_EVIDENCE)
            self.assertEqual(payload["totals"],report["totals"])
            self.assertEqual(payload["weekly"],report["weekly"])
            self.assertEqual(payload["account_rows_available"],60)
            self.assertLess(payload["account_rows_included"],60)

    def test_progress_only_reports_stages_and_character_count(self):
        from mediahub.ai import stream_report
        payload=(
            b'data: {"choices":[{"delta":{"reasoning_content":"private"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"abc"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"def"},"finish_reason":"stop"}]}\n\n'
            b'data: [DONE]\n\n')
        progress=[]
        result=stream_report(io.BytesIO(payload),time.monotonic(),lambda stage,count:progress.append((stage,count)))
        self.assertEqual(result,"abcdef")
        self.assertEqual(progress,[("reasoning",0),("writing",3),("writing",6)])
        self.assertNotIn("private",str(progress))
