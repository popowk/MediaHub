import unittest
from unittest.mock import patch,MagicMock
from mediahub.upstream_status import UpstreamStatus, UpstreamUnavailable, probe

class UpstreamStatusTest(unittest.TestCase):
    def test_health_requires_expected_response(self):
        with patch("mediahub.upstream_status.build_opener") as op:
            r=op.return_value.open.return_value.__enter__.return_value
            r.status=200
            r.read.return_value=b'{"status":"ok"}'
            self.assertTrue(probe(8000))
            self.assertEqual(op.return_value.open.call_args.args[0],"http://127.0.0.1:8000/health")
            r.read.return_value=b'{"other":"ok"}'
            self.assertFalse(probe(8000))
            op.return_value.open.side_effect=ConnectionRefusedError()
            self.assertFalse(probe(8000))
            from http.client import IncompleteRead
            op.return_value.open.side_effect=None
            r.read.side_effect=IncompleteRead(b'partial',12)
            self.assertFalse(probe(8000))

    def test_startup_status_retry_and_secret_exclusion(self):
        s=UpstreamStatus(8000)
        s.managed=True
        with patch("mediahub.upstream_status.probe",return_value=False):
            s.output("[CreatorHub] 正在安装 Patchright Chromium（首次下载耗时取决于网络）")
            self.assertEqual(s.status()["phase"],"installing")
            with self.assertRaises(UpstreamUnavailable):
                s.require()
            s.output("ModuleNotFoundError: secret-token")
            self.assertNotIn("secret-token",str(s.status()))
            s.set("failed",s.message,1)
            s.exited=True
            self.assertTrue(s.status()["can_retry"])
            self.assertEqual(s.status()["exit_code"],1)
            s.retry.set()
            self.assertFalse(s.status()["can_retry"])
        s.exited=False
        with patch("mediahub.upstream_status.probe",return_value=True):
            self.assertTrue(s.status()["ready"])
            s.require()
        with patch("mediahub.upstream_status.probe",return_value=False):
            self.assertEqual(s.status()["phase"],"offline")

    def test_short_cache_and_explicit_fresh_probe(self):
        s=UpstreamStatus(8000)
        with patch("mediahub.upstream_status.probe",return_value=True) as health,patch("mediahub.upstream_status.time.monotonic",return_value=100) as clock:
            for _ in range(20):
                self.assertTrue(s.status(max_age=2)["ready"])
            health.assert_called_once_with(8000)
            s.require()
            self.assertEqual(health.call_count,2)
            clock.return_value=103
            health.return_value=False
            self.assertFalse(s.status(max_age=2)["ready"])
            self.assertEqual(health.call_count,3)
            health.return_value=True
            s.set("starting","restart")
            self.assertTrue(s.status(max_age=2)["ready"])
            s.managed=True
            s.exited=True
            self.assertFalse(s.status(max_age=2)["ready"])
            self.assertEqual(health.call_count,4)

    def test_restart_invalidates_inflight_success_and_does_not_cache_it(self):
        s=UpstreamStatus(8000)
        def old_health(port):
            s.set("starting","重新启动")
            return True
        with patch("mediahub.upstream_status.probe",side_effect=old_health):
            result=s.status(max_age=2)
            self.assertFalse(result["ready"])
            self.assertEqual(result["phase"],"starting")
        with patch("mediahub.upstream_status.probe",return_value=True) as check:
            self.assertTrue(s.status(max_age=2)["ready"])
            check.assert_called_once_with(8000)
