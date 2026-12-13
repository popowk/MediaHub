import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.shared_ai import SharedAI


class SharedAIRevisionTest(unittest.TestCase):
    def test_config_saved_during_sync_remains_pending(self):
        wb=SimpleNamespace(settings=Mock(),upstream_status=Mock(),logger=Mock())
        old=SimpleNamespace(enabled=True,model="old")
        new=SimpleNamespace(enabled=True,model="new")
        wb.settings.get.return_value=old
        wb.upstream_status.status.return_value={"ready":True}
        shared=SharedAI(wb)
        shared.configure(8001)
        def save_during_sync(cfg):
            self.assertIs(cfg,old)
            wb.settings.get.return_value=new
            shared.invalidate()
            shared.tick(now=101)
        with patch.object(shared,"sync",side_effect=save_during_sync) as sync:
            shared.tick(now=100)
            sync.assert_called_once_with(old)
        self.assertEqual(shared.public()["status"],"pending")
        self.assertEqual(shared.next_check,0)
        with patch.object(shared,"sync") as sync:
            shared.tick(now=101)
            sync.assert_called_once_with(new)
            shared.tick(now=102)
            sync.assert_called_once_with(new)
        self.assertEqual(shared.public()["model"],"new")
        self.assertEqual(wb.upstream_status.status.call_count,2)

    def test_config_saved_during_health_probe_skips_stale_sync(self):
        wb=SimpleNamespace(settings=Mock(),upstream_status=Mock(),logger=Mock())
        wb.settings.get.return_value=SimpleNamespace(enabled=True,model="old")
        shared=SharedAI(wb)
        shared.configure(8001)
        def health(**kwargs):
            self.assertEqual(kwargs,{"max_age":2})
            shared.invalidate()
            return {"ready":True}
        wb.upstream_status.status.side_effect=health
        with patch.object(shared,"sync") as sync:
            shared.tick(now=100)
            sync.assert_not_called()
        self.assertEqual(shared.public()["status"],"pending")
        self.assertEqual(shared.next_check,0)
