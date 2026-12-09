import json
import threading
import unittest
from unittest.mock import Mock, patch

from mediahub.inbox_sync import InboxSync


class InboxSyncTest(unittest.TestCase):
    def test_active_douyin_accounts_only_and_cooldown(self):
        wb=Mock(upstream_port=53271)
        wb.stop_event=threading.Event()
        wb.upstream_status.status.return_value={"ready":True}
        accounts=[{"id":1,"status":"active"},{"id":2,"status":"invalid"},{"id":3,"status":"active"}]
        response=Mock(status=200)
        response.read.return_value=b'{"ok":true,"fetched":2,"added":1,"messages":1,"source":"api","text":"private"}'
        task=InboxSync()
        with patch("mediahub.inbox_sync.catalog.accounts",return_value=accounts) as directory, patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value=response
            task.run(wb)
            self.assertEqual(connection.call_count,2)
            self.assertEqual([c.args[:2] for c in connection.return_value.request.call_args_list],
                             [("POST","/api/accounts/1/dm/sync"),("POST","/api/accounts/3/dm/sync")])
            directory.assert_called_with(wb.source,"douyin")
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
        with patch("mediahub.inbox_sync.catalog.accounts",return_value=[{"id":1,"status":"active"}]), patch("mediahub.inbox_sync.http.client.HTTPConnection") as connection:
            connection.return_value.getresponse.side_effect=TimeoutError()
            task.run(wb)
            self.assertEqual(task.public()["accounts"][0]["state"],"uncertain")
            task.run(wb)
            self.assertEqual(connection.call_count,1)
