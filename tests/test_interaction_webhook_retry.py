import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from mediahub.interaction_probe import InteractionProbe, save_observation, xhs_events
from mediahub.notifications import Notifications


class InteractionWebhookRetryTest(unittest.TestCase):
    def test_rate_limit_waits_across_restart_and_retries_once(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            probe = InteractionProbe(path)
            probe.configure(True)
            n = Notifications()
            n.add("bot", "https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh", platform="xhs")
            with patch("mediahub.notifications.time.time", return_value=now-60):
                n.configure_interaction("bot", "likes", True)
            events = xhs_events("likes", {"messageList":[{"id":"1","time":now-5,"title":"点赞"}]}, now)
            save_observation(path,"xhs",5,"likes",200,"messageList",1,events)
            wb = SimpleNamespace(notifications=n,source=None,stop_event=threading.Event(),logger=Mock())
            accounts = [{"id":5,"platform":"xhs","status":"active","nickname":"账号"}]
            rejection = HTTPError("https://example.invalid",429,"rate limited",{"Retry-After":"90"},None)
            with patch("mediahub.catalog.accounts",return_value=accounts),patch("mediahub.notifications.deliver",side_effect=[rejection,None]) as send:
                with patch("mediahub.interaction_probe.time.time",return_value=now):
                    probe.deliver_optional(wb)
                    probe.deliver_optional(wb)
                self.assertEqual(send.call_count,1)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT state,attempts,next_attempt FROM interaction_delivery").fetchone(),("retry",1,now+90))
                probe = InteractionProbe(path)
                with patch("mediahub.interaction_probe.time.time",return_value=now+89):
                    probe.deliver_optional(wb)
                self.assertEqual(send.call_count,1)
                with patch("mediahub.interaction_probe.time.time",return_value=now+90):
                    probe.deliver_optional(wb)
                    probe.deliver_optional(wb)
                self.assertEqual(send.call_count,2)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT state,attempts,next_attempt FROM interaction_delivery").fetchone(),("sent",2,None))

    def test_only_explicit_rate_limit_is_retryable(self):
        now = int(time.time())
        self.assertIsNone(InteractionProbe.retry_due(TimeoutError(),1,now))
        self.assertIsNone(InteractionProbe.retry_due(HTTPError("https://example.invalid",503,"error",{},None),1,now))
        self.assertEqual(InteractionProbe.retry_due(HTTPError("https://example.invalid",429,"limit",{},None),2,now),now+120)
