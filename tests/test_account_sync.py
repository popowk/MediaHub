import logging
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from mediahub.account_sync import AccountSync

class AccountSyncTest(unittest.TestCase):
    def test_schedule_and_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            service=AccountSync(path)
            wb=SimpleNamespace(source=Path(tmp)/"source.db",upstream_port=8000,
                upstream_status=Mock(),logger=logging.getLogger("sync-test"),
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
                self.assertIn("读取 10 条",service.public()["runs"][0]["detail"])
                service.tick(wb,13631)
                send.assert_called_once()
                self.assertEqual(AccountSync(path).public()["plans"][0]["due"],17200)
                account["status"]="invalid"
                service.tick(wb,17200)
                self.assertEqual(service.public()["plans"][0]["enabled"],0)
                self.assertEqual(service.public()["runs"][0]["status"],"skipped")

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
