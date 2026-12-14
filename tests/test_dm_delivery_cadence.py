"""Local delivery scheduling regressions, without platform or robot traffic."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.web import Workbench


class DeliveryCadenceTests(unittest.TestCase):
    def workbench(self):
        wb=SimpleNamespace(stop_event=Mock(),notify_wake=Mock(),
            notify_lock=Mock(),dm_queue=Mock(),notifications=Mock(),
            source=Mock(),logger=Mock(),alerts=Mock(),channels_login_alerts=Mock())
        wb.notify_lock.acquire.return_value=True
        wb.dm_queue.next_delivery_wait.return_value=5
        wb.stop_event.is_set.return_value=False
        return wb

    def stop_after_idle(self,wb):
        wb.notify_wake.wait.side_effect=lambda _:setattr(wb.stop_event.is_set,"return_value",True)

    def test_successful_batches_continue_at_bounded_cadence(self):
        wb=self.workbench()
        wb.dm_queue.drain_live.side_effect=[10,2,0]
        self.stop_after_idle(wb)
        with patch("mediahub.web.time.monotonic",return_value=100):
            Workbench.notification_loop(wb)
        self.assertEqual(wb.dm_queue.drain_live.call_count,3)
        self.assertEqual([call.args for call in wb.stop_event.wait.call_args_list],[(1,),(1,)])
        wb.notify_wake.wait.assert_called_once_with(5)
        self.assertEqual(wb.notify_lock.release.call_count,3)
        wb.alerts.tick.assert_called_once_with(wb)

    def test_failed_batch_does_not_spin_or_skip_lock_release(self):
        wb=self.workbench()
        wb.dm_queue.drain_live.side_effect=RuntimeError("local test")
        self.stop_after_idle(wb)
        with patch("mediahub.web.log_error") as logged:
            Workbench.notification_loop(wb)
        wb.notify_wake.wait.assert_called_once_with(5)
        wb.stop_event.wait.assert_not_called()
        wb.notify_lock.release.assert_called_once()
        logged.assert_called_once()

    def test_manual_send_lock_is_rechecked_without_external_send(self):
        wb=self.workbench()
        wb.notify_lock.acquire.side_effect=[False,True]
        wb.dm_queue.drain_live.return_value=0
        self.stop_after_idle(wb)
        Workbench.notification_loop(wb)
        wb.stop_event.wait.assert_called_once_with(1)
        wb.dm_queue.drain_live.assert_called_once_with(wb.notifications,source=wb.source,stop_event=wb.stop_event)
        wb.notify_lock.release.assert_called_once()

    def test_shutdown_during_batch_does_not_wait_or_run_alert(self):
        wb=self.workbench()
        def drain(*args,**kwargs):
            wb.stop_event.is_set.return_value=True
            return 2
        wb.dm_queue.drain_live.side_effect=drain
        Workbench.notification_loop(wb)
        wb.notify_wake.wait.assert_not_called()
        wb.stop_event.wait.assert_not_called()
        wb.alerts.tick.assert_not_called()
        wb.notify_lock.release.assert_called_once()

    def test_idle_worker_wakes_at_next_local_delivery_deadline(self):
        wb=self.workbench()
        wb.dm_queue.drain_live.return_value=0
        wb.dm_queue.next_delivery_wait.return_value=1.25
        self.stop_after_idle(wb)
        Workbench.notification_loop(wb)
        wb.notify_wake.wait.assert_called_once_with(1.25)
        wb.notify_lock.release.assert_called_once()

    def test_deadline_query_failure_keeps_worker_alive_at_idle_cadence(self):
        wb=self.workbench()
        wb.dm_queue.drain_live.return_value=0
        wb.dm_queue.next_delivery_wait.side_effect=RuntimeError("local test")
        self.stop_after_idle(wb)
        with patch("mediahub.web.log_error") as logged:
            Workbench.notification_loop(wb)
        wb.notify_wake.wait.assert_called_once_with(5)
        logged.assert_called_once()
