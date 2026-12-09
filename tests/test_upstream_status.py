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
