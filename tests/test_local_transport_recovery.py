"""Local loopback recovery must not weaken native platform cooldowns."""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.inbox_realtime import InboxRealtime, LOCAL_REFUSED_RETRY_SECONDS


class LocalTransportRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.task=InboxRealtime(Path(tmp.name)/"notifications.sqlite")
        self.task.configure(True)
        self.wb=SimpleNamespace(upstream_port=12345,source=Path(tmp.name)/"source.db",
            stop_event=threading.Event(),upstream_status=Mock())
        self.wb.upstream_status.status.return_value={"ready":True}

    def test_refused_loopback_connect_recovers_after_bounded_delay(self):
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as factory,patch(
                "mediahub.inbox_realtime.time.monotonic",return_value=100) as clock:
            conn=factory.return_value
            conn.connect.side_effect=ConnectionRefusedError("local test")
            self.task.run(self.wb,1,threading.Event())
            conn.request.assert_not_called()
            conn.close.assert_called_once()
            self.assertEqual(self.task.next_due[1],100+LOCAL_REFUSED_RETRY_SECONDS)
            with patch("mediahub.inbox_realtime.catalog.accounts",return_value=[{"id":1,"status":"active"}]),patch(
                    "mediahub.inbox_realtime.threading.Thread") as worker:
                clock.return_value=129
                self.task.tick(self.wb)
                worker.assert_not_called()
                clock.return_value=130
                self.wb.upstream_status.status.return_value={"ready":False}
                self.task.tick(self.wb)
                worker.assert_not_called()
                self.wb.upstream_status.status.return_value={"ready":True}
                self.task.tick(self.wb)
                worker.assert_called_once()

    def test_request_error_after_tcp_connect_keeps_full_cooldown(self):
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as factory,patch(
                "mediahub.inbox_realtime.time.monotonic",return_value=100):
            factory.return_value.request.side_effect=ConnectionRefusedError("ambiguous")
            self.task.run(self.wb,1,threading.Event())
            self.assertEqual(self.task.next_due[1],400)

    def test_non_refused_connect_error_keeps_full_cooldown(self):
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as factory,patch(
                "mediahub.inbox_realtime.time.monotonic",return_value=100):
            factory.return_value.connect.side_effect=TimeoutError("ambiguous")
            self.task.run(self.wb,1,threading.Event())
            factory.return_value.request.assert_not_called()
            self.assertEqual(self.task.next_due[1],400)

    def test_shutdown_during_connect_does_not_submit_subscription(self):
        stop=threading.Event()
        self.task.workers[1]=(stop,Mock())
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as factory:
            conn=factory.return_value
            conn.connect.side_effect=self.task.shutdown
            self.task.run(self.wb,1,stop)
            conn.request.assert_not_called()
            conn.getresponse.assert_not_called()
            conn.close.assert_called_once()
        self.assertFalse(self.task.stream_sockets)
        self.assertNotIn(1,self.task.next_due)

    def test_cancel_during_request_interrupts_registered_transport(self):
        stop=threading.Event()
        self.task.workers[1]=(stop,Mock())
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as factory:
            conn=factory.return_value
            conn.request.side_effect=lambda *args,**kwargs:self.task.configure(False)
            self.task.run(self.wb,1,stop)
            conn.sock.shutdown.assert_called_once()
            conn.getresponse.assert_not_called()
            conn.close.assert_called_once()
        self.assertFalse(self.task.stream_sockets)
        self.assertNotIn(1,self.task.next_due)
