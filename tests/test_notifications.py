import unittest
from unittest.mock import patch

from mediahub.notifications import Notifications, validate_url


class NotificationTest(unittest.TestCase):
    def test_summary_omits_incomplete_changes_and_comment_content(self):
        from mediahub.notifications import report_summary
        totals={key:{"delta":None,"covered":0,"total":2}
                for key in ("plays","reads","impressions","likes","comments","shares","favorites")}
        totals["plays"].update(delta=207,covered=2)
        totals["likes"].update(delta=51,covered=1)
        body=report_summary({"start":"2026-12-01T00:00:00Z","end":"2026-12-08T00:00:00Z",
            "evidence":{"totals":totals,"account_count":1,"work_count":2},"markdown":"客户原文"})
        self.assertIn("播放变化 +207",body)
        for term in ("覆盖","未知","点赞","评论","客户原文"):
            self.assertNotIn(term,body)

    def test_multiple_destinations_and_secret_redaction(self):
        n = Notifications()
        n.add("a", "https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh", "private-secret")
        n.add("b", "https://open.feishu.cn/open-apis/bot/v2/hook/ijklmnop")
        self.assertNotIn("abcdefgh", str(n.public()))
        self.assertNotIn("private-secret", str(n.public()))
        with patch("mediahub.notifications.deliver", side_effect=[None, OSError("private-url")]) as deliver:
            result = n.send(["a","b","a"], "test")
            self.assertEqual(deliver.call_count, 2)
            self.assertEqual([r["status"] for r in result], ["sent","failed"])
            self.assertNotIn("private-url", str(result))
        self.assertEqual(len(n.delete("a")), 1)

    def test_only_official_webhook_hosts(self):
        for url in ["http://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",
                    "https://example.org/open-apis/bot/v2/hook/abcdefgh",
                    "https://open.feishu.cn@evil.example/open-apis/bot/v2/hook/abcdefgh"]:
            with self.assertRaises(ValueError):
                validate_url(url)


    def test_dingtalk_signed_text_and_legacy_feishu_compatibility(self):
        import base64
        import hashlib
        import hmac
        import json
        from urllib.parse import urlsplit, parse_qs
        from mediahub.notifications import deliver, beijing_time
        n=Notifications()
        old="https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh"
        ding="https://oapi.dingtalk.com/robot/send?access_token=abcdefgh"
        n.add("old",old,dm_enabled=True)
        route=n.routes()["old"]["route_id"]
        n.add("old",old,dm_enabled=True)
        self.assertEqual(n.routes()["old"]["route_id"],route)
        n.add("ding",ding,"SEC-test",provider="dingtalk")
        self.assertEqual(n.public()[1]["provider"],"dingtalk")
        self.assertNotIn("SEC-test",str(n.public()))
        self.assertNotIn("abcdefgh",str(n.public()))
        with patch("mediahub.notifications.build_opener") as opener, patch("mediahub.notifications.time.time",return_value=1700000000):
            response=opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value=b'{"errcode":0,"errmsg":"ok"}'
            deliver(n.targets["ding"],"MediaHub 私信")
            request=opener.return_value.open.call_args.args[0]
            params=parse_qs(urlsplit(request.full_url).query)
            self.assertEqual(params["timestamp"],["1700000000000"])
            expected=base64.b64encode(hmac.new(b"SEC-test",b"1700000000000\nSEC-test",hashlib.sha256).digest()).decode()
            self.assertEqual(params["sign"],[expected])
            self.assertEqual(json.loads(request.data),{"msgtype":"text","text":{"content":"MediaHub 私信"}})
            response.read.return_value=b'{"errcode":310000,"errmsg":"private token"}'
            from mediahub.diagnostics import ProviderError
            with self.assertRaises(ProviderError):
                deliver(n.targets["ding"],"test")
            response.read.return_value=b'{"code":0}'
            deliver(n.targets["old"],"legacy")
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual(json.loads(request.data),{"msg_type":"text","content":{"text":"legacy"}})
        self.assertEqual(beijing_time("2026-12-10T02:11:00+00:00"),"2026-12-10 10:11:00")
        for bad in ("http://oapi.dingtalk.com/robot/send?access_token=abcdefgh",
                    "https://oapi.dingtalk.com.evil.org/robot/send?access_token=abcdefgh",
                    ding+"&sign=untrusted",ding+"#frag"):
            with self.assertRaises(ValueError):
                validate_url(bad,"dingtalk")

    def test_independent_interaction_routes_and_scope_changes(self):
        n=Notifications()
        url="https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh"
        n.add("a",url,platform="xhs",account="2")
        n.configure_interaction("a","likes",True)
        first=n.interaction_routes()[0][2]["id"]
        n.configure_interaction("a","connections",True)
        self.assertEqual(n.interaction_routes()[0][2]["id"],first)
        self.assertEqual(n.public()[0]["interaction_categories"],["connections","likes"])
        n.add("a",url,dm_enabled=True,platform="xhs",account="2")
        self.assertEqual(n.interaction_routes()[0][2]["id"],first)
        n.add("a",url,platform="xhs",account="3")
        self.assertIsNone(n.interaction_target("a","likes",first))
        n.configure_interaction("a","likes",False)
        self.assertEqual(n.public()[0]["interaction_categories"],["connections"])
