import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch

from mediahub.inbox_realtime import InboxRealtime,MAX_STREAMS


class InboxRealtimeTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"notifications.sqlite"
        self.wb=SimpleNamespace(upstream_port=12345,source=Path(tmp.name)/"upstream.sqlite",
                                stop_event=threading.Event(),upstream_status=Mock())
        self.wb.upstream_status.status.return_value={"ready":True}

    def test_settings_persist_and_disabled_stops_worker(self):
        task=InboxRealtime(self.path)
        self.assertFalse(task.public()["enabled"])
        task.configure(True)
        self.assertTrue(InboxRealtime(self.path).public()["enabled"])
        stop=threading.Event()
        task.workers[1]=(stop,Mock())
        task.configure(False)
        self.assertTrue(stop.is_set())
        self.assertFalse(InboxRealtime(self.path).public()["enabled"])
        with self.assertRaises(ValueError):
            task.configure("true")

    def test_ready_is_not_message_and_body_never_retained(self):
        task=InboxRealtime(self.path)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream; charset=utf-8"
            response.readline.side_effect=[b"event: ready\n",b"data: {}\n",b"\n",
                b": keepalive\n",b"\n",b"data: private-message\n",b"\n",b""]
            with patch.object(task,"set_state",wraps=task.set_state) as states:
                task.run(self.wb,1,threading.Event())
                self.assertEqual([c.args[1] for c in states.call_args_list],
                                 ["connecting","subscribed","receiving","fallback"])
            self.assertNotIn("private-message",str(task.public()))
            self.assertIn("last_event",task.public()["accounts"][0])
            connection.return_value.close.assert_called_once()
            self.assertEqual(connection.return_value.request.call_args.args[:2],
                             ("GET","/api/dm/stream?account_id=1"))

    def test_account_limit_and_disabled_tick(self):
        task=InboxRealtime(self.path)
        accounts=[{"id":i,"platform":"douyin","status":"active"} for i in range(1,8)]
        accounts.insert(0,{"id":99,"platform":"douyin","status":"invalid"})
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts) as directory,patch("mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            directory.assert_not_called()
            task.configure(True)
            task.tick(self.wb)
            self.assertEqual(worker.call_count,MAX_STREAMS)
            self.assertNotIn(99,task.workers)
            self.assertEqual(len(task.workers),MAX_STREAMS)
            directory.assert_called_once_with(self.wb.source,"douyin")
