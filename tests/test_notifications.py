import unittest
from unittest.mock import patch

from mediahub.notifications import Notifications, validate_url


class NotificationTest(unittest.TestCase):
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
