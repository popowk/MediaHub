import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from mediahub.supervisor import Supervisor, open_workbench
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

    def test_open_workbench_waits_for_listener(self):
        with patch("mediahub.supervisor.workbench_ready",side_effect=[False,True]), patch(
                "mediahub.supervisor.time.sleep") as sleep, patch(
                "mediahub.supervisor.browser_address",return_value="http://127.0.0.1:8001"), patch(
                "mediahub.supervisor.webbrowser.open") as browser:
            open_workbench()
            sleep.assert_called_once()
            browser.assert_called_once_with("http://127.0.0.1:8001")
        with patch("mediahub.supervisor.workbench_ready",return_value=False), patch(
                "mediahub.supervisor.webbrowser.open") as browser:
            with self.assertRaises(RuntimeError):
                open_workbench(timeout=0)
            browser.assert_not_called()

    def test_runtime_matches_version_and_pid(self):
        from mediahub.supervisor import runtime_ready
        with patch("mediahub.supervisor.build_opener") as op:
            response=op.return_value.open.return_value.__enter__.return_value
            response.status=200
            response.read.return_value=b'{"service":"MediaHub","pid":123,"version":"0.2.0"}'
            self.assertTrue(runtime_ready(123,"0.2.0"))
            self.assertFalse(runtime_ready(124,"0.2.0"))
            self.assertFalse(runtime_ready(123,"0.1.0"))

    def test_direct_health_distinguishes_empty_response_and_wrong_process(self):
        import http.client
        from mediahub.supervisor import listener_health
        with patch("mediahub.supervisor.http.client.HTTPConnection") as connect:
            connection=connect.return_value
            response=connection.getresponse.return_value
            response.status=200
            response.read.return_value=b'{"service":"MediaHub","pid":123,"version":"test"}'
            self.assertEqual(listener_health(123),"ready")
            self.assertEqual(listener_health(124),"process_mismatch")
            connection.getresponse.side_effect=http.client.RemoteDisconnected()
            self.assertEqual(listener_health(123),"empty_response")
            connection.getresponse.side_effect=TimeoutError()
            self.assertEqual(listener_health(123),"timeout")
            connection.close.assert_called()

    def test_live_process_health_failure_is_not_mistaken_for_process_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            child=Mock(pid=123)
            child.poll.return_value=None
            with patch("mediahub.supervisor.subprocess.Popen",return_value=child), patch(
                    "mediahub.supervisor.time.monotonic",return_value=0) as clock, patch(
                    "mediahub.supervisor.listener_health",side_effect=["empty_response","empty_response","empty_response","ready"]):
                s=Supervisor(Path(tmp))
                s.start()
                try:
                    for now in (20,30,40):
                        clock.return_value=now
                        s.tick()
                    self.assertEqual(s.status()["health_failures"],3)
                    self.assertEqual(s.status()["health"],"empty_response")
                    self.assertTrue(s.status()["running"])
                    clock.return_value=50
                    s.tick()
                    self.assertEqual(s.status()["health"],"ready")
                    self.assertEqual(s.status()["health_failures"],0)
                finally:
                    s._close_log()

    def test_update_health_success_and_rollback(self):
        import json
        from unittest.mock import call
        for fail in (False,True):
            with self.subTest(fail=fail),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                s=Supervisor(root,python="python")
                target="v0.2.0-abcdef012345.zip"
                archive=root/"data"/"updates"/target
                archive.parent.mkdir(parents=True)
                archive.touch()
                folder=root/"data"/"rollbacks"/("a"*32)
                request={"id":"1"*32,"action":"update","target":target}
                def command(args,**kwargs):
                    if "mediahub.install_update" in args:
                        folder.mkdir(parents=True)
                        (folder/"journal.json").write_text(json.dumps({"tag":"v0.2.0","status":"installed"}))
                with patch("mediahub.install_update.verify",return_value={"tag":"v0.2.0"}),patch.object(s,"stop"),patch.object(s,"assert_stopped"),patch.object(s,"start") as start,patch("mediahub.supervisor.subprocess.run",side_effect=command),patch("mediahub.supervisor.restore_code") as rollback,patch.object(s,"await_runtime",side_effect=[RuntimeError("startup error"),None] if fail else [None]) as ready:
                    s.maintain(request)
                    state=s.handoff.status()
                    self.assertEqual(state["state"],"failed" if fail else "completed")
                    if fail:
                        rollback.assert_called_once_with(root,folder)
                        self.assertIn("旧版网页服务已恢复",state["message"])
                        self.assertEqual(ready.call_args_list,[call("0.2.0"),call()])
                        self.assertEqual(start.call_count,2)
                    else:
                        rollback.assert_not_called()
                        ready.assert_called_once_with("0.2.0")
