import logging
import threading
import unittest
from types import SimpleNamespace

from mediahub.web import Workbench


class EventDeliveryWorkersTest(unittest.TestCase):
    def test_blocked_comment_does_not_block_interaction(self):
        wb=Workbench.__new__(Workbench)
        wb.stop_event=threading.Event()
        wb.comment_notify_wake=threading.Event()
        wb.interaction_notify_wake=threading.Event()
        wb.logger=logging.getLogger("test.event.workers")
        comment_entered=threading.Event()
        comment_release=threading.Event()
        interaction_entered=threading.Event()

        def comment(_):
            comment_entered.set()
            comment_release.wait(5)
            return False

        def interaction(_):
            interaction_entered.set()
            return False

        wb.comment_notifications=SimpleNamespace(tick=comment)
        wb.interaction_probe=SimpleNamespace(deliver_optional=interaction)
        comment_worker=threading.Thread(target=wb.comment_notification_loop,daemon=True)
        interaction_worker=threading.Thread(target=wb.interaction_notification_loop,daemon=True)
        comment_worker.start()
        try:
            self.assertTrue(comment_entered.wait(2))
            interaction_worker.start()
            self.assertTrue(interaction_entered.wait(2))
            self.assertFalse(comment_release.is_set())
        finally:
            wb.stop_event.set()
            wb.comment_notify_wake.set()
            wb.interaction_notify_wake.set()
            comment_release.set()
            comment_worker.join(3)
            if interaction_worker.ident is not None:
                interaction_worker.join(3)
        self.assertFalse(comment_worker.is_alive())
        self.assertFalse(interaction_worker.is_alive())
