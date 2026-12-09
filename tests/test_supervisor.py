import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from mediahub.supervisor import Supervisor
from mediahub.instance import instance_lock


class SupervisorTest(unittest.TestCase):
    def test_start_stop_owned_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            child=Mock(pid=123456)
            child.poll.return_value=None
            child.wait.side_effect=lambda **kwargs: setattr(child.poll,"return_value",0)
            with patch("mediahub.supervisor.subprocess.Popen",return_value=child) as spawn, patch("mediahub.supervisor.os.killpg",create=True) as kill:
                s=Supervisor(root,python="python")
                self.assertTrue(s.start())
                self.assertFalse(s.start())
                self.assertTrue(s.status()["running"])
                s.stop()
                self.assertFalse(s.status()["running"])
                self.assertEqual(spawn.call_count,1)
                self.assertFalse(s.wanted)

    def test_restart_limit_and_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            child=Mock(pid=123456)
            child.poll.return_value=1
            with patch("mediahub.supervisor.subprocess.Popen",return_value=child) as spawn, patch("mediahub.supervisor.time.monotonic",return_value=0) as clock:
                s=Supervisor(Path(tmp),restart_limit=1)
                s.start()
                s.tick()
                self.assertEqual(spawn.call_count,1)
                clock.return_value=6
                s.tick()
                self.assertEqual(spawn.call_count,2)
                s.tick()
                self.assertFalse(s.status()["wanted"])
                self.assertEqual(spawn.call_count,2)

    def test_existing_service_is_not_taken_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with instance_lock(root/"data"), patch("mediahub.supervisor.subprocess.Popen") as spawn:
                s=Supervisor(root)
                with self.assertRaises(RuntimeError):
                    s.start()
                spawn.assert_not_called()
