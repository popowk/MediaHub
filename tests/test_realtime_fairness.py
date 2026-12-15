"""Regression tests for bounded, non-preemptive local SSE slot fairness."""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.inbox_realtime import InboxRealtime, MAX_PRIORITY_WAIT_SECONDS, MAX_STREAMS


class RealtimeFairnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wb=SimpleNamespace(stop_event=threading.Event(),
            source=Path(self.tmp.name)/"source.db",upstream_status=Mock(),upstream_port=8000)
        self.wb.upstream_status.status.return_value={"ready":True}
        self.task=InboxRealtime(Path(self.tmp.name)/"notifications.db",
            notification_routes=lambda:{"a":{"platform":"douyin","account":"1"},
                                         "b":{"platform":"douyin","account":"2"},
                                         "c":{"platform":"douyin","account":"3"}})
        self.task.configure(True)

    def test_aged_nonpriority_account_gets_free_slot_without_eviction(self):
        accounts=[{"id":i,"status":"active"} for i in range(1,7)]
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts),patch(
                "mediahub.inbox_realtime.threading.Thread",side_effect=lambda **_:Mock()) as worker,patch(
                "mediahub.inbox_realtime.time.monotonic",return_value=100) as clock:
            self.task.tick(self.wb)
            self.assertEqual(set(self.task.workers),{1,2,3})
            clock.return_value=100+MAX_PRIORITY_WAIT_SECONDS+1
            self.task.tick(self.wb)
            self.assertEqual(set(self.task.workers),{1,2,3})
            self.assertFalse(any(stop.is_set() for stop,_ in self.task.workers.values()))
            # Accounts 4–6 have waited; release all three slots while
            # retaining native cooldowns on the previously connected accounts.
            for _,thread in self.task.workers.values():
                thread.is_alive.return_value=False
            self.task.next_due[1]=clock.return_value+300
            self.task.next_due[2]=clock.return_value+300
            self.task.next_due[3]=clock.return_value+300
            self.task.tick(self.wb)
            self.assertEqual(set(self.task.workers),{4,5,6})
            self.assertEqual(len(self.task.workers),MAX_STREAMS)
            self.assertGreater(self.task.next_due[1],clock.return_value)
            self.assertEqual(worker.call_count,6)

    def test_age_never_bypasses_cooldown_and_is_reset_when_unavailable(self):
        accounts=[{"id":i,"status":"active"} for i in range(1,6)]
        self.task.wait_since[4]=1
        self.task.next_due[4]=5000
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts),patch(
                "mediahub.inbox_realtime.threading.Thread",side_effect=lambda **_:Mock()),patch(
                "mediahub.inbox_realtime.time.monotonic",return_value=2000):
            self.task.tick(self.wb)
            self.assertNotIn(4,self.task.workers)
            self.assertNotIn(4,self.task.wait_since)
            self.assertEqual(self.task.next_due[4],5000)
            self.assertIn(5,self.task.wait_since)
            self.wb.upstream_status.status.return_value={"ready":False}
            self.task.tick(self.wb)
            self.assertEqual(self.task.wait_since,{})
            # Inventory loss must not create a new priority override.
            # The real failure deadline remains unchanged.
            self.assertEqual(self.task.next_due[4],5000)

    def test_superseded_at_renewal_boundary_retains_failure_backoff(self):
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection,patch(
                "mediahub.inbox_realtime.time.monotonic",side_effect=[100,101,102,700,700]):
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            response.readline.side_effect=[b"event: superseded\n",b"\n"]
            self.task.run(self.wb,1,threading.Event())
        self.assertEqual(self.task.next_due[1],1000)
