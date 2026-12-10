import json
import tempfile
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from mediahub.inbox_sync import InboxSync


class InboxSyncTest(unittest.TestCase):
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
