import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock

from mediahub import shipinhao_reply as reply


class ChannelsReplyTest(unittest.TestCase):
    def fixture(self,send_result,peer="customer"):
        page=SimpleNamespace(url=reply.PAGE,goto=AsyncMock(),close=AsyncMock())
        page.evaluate=AsyncMock(side_effect=[
            {"status":201,"body":json.dumps({"data":{"finderUsername":"self"}})},
            {"status":200,"body":json.dumps({"data":{"sessionInfo":[{"sessionId":"thread","username":peer}]}})},
            send_result])
        mgr=SimpleNamespace(new_page=AsyncMock(return_value=page),finish_page=AsyncMock())
        return mgr,page

    def test_explicit_ack_and_exact_recipient(self):
        mgr,page=self.fixture({"status":200,"body":'{"errCode":0,"data":{}}'})
        mark=Mock()
        identity=object()
        result=asyncio.run(reply.send_text(mgr,identity,"thread","customer","hello",mark))
        self.assertEqual(result,(True,""))
        mark.assert_called_once_with()
        self.assertEqual(page.evaluate.await_count,3)
        request=page.evaluate.call_args.args[1]
        self.assertEqual(request["url"],reply.SEND_URL)
        pack=request["payload"]["msgPack"]
        self.assertEqual((pack["sessionId"],pack["fromUsername"],pack["toUsername"],pack["textMsg"]["content"]),
                         ("thread","self","customer","hello"))
        mgr.finish_page.assert_awaited_once_with(identity,page)

    def test_recipient_mismatch_does_not_send(self):
        mgr,page=self.fixture({"status":200,"body":'{"errCode":0}'},peer="someone-else")
        mark=Mock()
        ok,error=asyncio.run(reply.send_text(mgr,object(),"thread","customer","hello",mark))
        self.assertFalse(ok)
        self.assertTrue(error.startswith("invalid_target:"))
        mark.assert_not_called()
        self.assertEqual(page.evaluate.await_count,2)

    def test_no_retry_after_dispatch_and_no_http_only_success(self):
        for result in ({"status":200,"body":"{}"},{"status":429},
                       {"status":201,"body":'{"errCode":-1}'},
                       {"status":200,"body":'{"errCode":0,"data":{"baseResp":{"errCode":-1}}}'},
                       TimeoutError()):
            with self.subTest(result=result):
                mgr,page=self.fixture(result)
                mark=Mock()
                self.assertEqual(asyncio.run(reply.send_text(mgr,object(),"thread","customer","hello",mark)),
                                 (False,reply.UNCERTAIN))
                mark.assert_called_once_with()
                self.assertEqual(page.evaluate.await_count,3)

    def test_invalid_content_never_opens_browser(self):
        mgr,page=self.fixture({"status":200,"body":'{"errCode":0}'})
        mark=Mock()
        ok,_=asyncio.run(reply.send_text(mgr,object(),"thread","customer"," ",mark))
        self.assertFalse(ok)
        mgr.new_page.assert_not_awaited()
        mark.assert_not_called()

    def test_explicit_ack_variants_and_conflicting_codes(self):
        for raw in ({"errcode":"0"},{"baseResp":{"errCode":0}},{"data":{"baseResp":{"errcode":0}}},
                    {"errCode":0,"data":{"baseResp":{"errcode":"0"}}}):
            with self.subTest(raw=raw):
                mgr,page=self.fixture({"status":201,"body":json.dumps(raw)})
                mark=Mock()
                self.assertEqual(asyncio.run(reply.send_text(mgr,object(),"thread","customer","hello",mark)),(True,""))
                mark.assert_called_once_with()
                self.assertEqual(page.evaluate.await_count,3)
        for raw in ({"errCode":False},{"errCode":None},{"data":{}},{"errCode":0,"errcode":1},
                    {"errCode":0,"baseResp":{"errCode":1}},{"errCode":0,"data":{"baseResp":None}}):
            with self.subTest(raw=raw):
                self.assertFalse(reply.acknowledged(raw))
