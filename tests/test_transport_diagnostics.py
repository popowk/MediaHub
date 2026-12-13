"""Independent bounded local transport diagnostics tests."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.transport_diagnostics import TransportDiagnostics, diagnose


class TransportDiagnosticsTests(unittest.TestCase):
    def test_probe_summary_never_confuses_local_and_platform_health(self):
        ok={"status":200,"complete":True}
        fail={"error":"TimeoutError"}
        all_ok={name:ok for name in ("gateway_health","upstream_health","gateway_proxies","upstream_proxies")}
        self.assertEqual(diagnose(all_ok)["code"],"local_ok")
        self.assertEqual(diagnose({**all_ok,"upstream_health":fail})["code"],"upstream_health")
        self.assertEqual(diagnose({**all_ok,"gateway_proxies":fail})["code"],"gateway_read")
        self.assertEqual(diagnose({**all_ok,"gateway_proxies":{"status":200,"sample_limited":True,"complete":False}})["code"],"unknown")
        self.assertEqual(diagnose({})["code"],"unknown")

    def test_closed_listener_does_not_start_diagnostic_thread(self):
        d=TransportDiagnostics()
        d.init_transport_diagnostics(Mock(),8000)
        d.close_transport_diagnostics()
        with patch("mediahub.transport_diagnostics.threading.Thread") as thread:
            d.schedule_probe()
            thread.assert_not_called()

    def test_probe_closes_response_and_stops_after_listener_retired(self):
        d=TransportDiagnostics()
        d.init_transport_diagnostics(Mock(),8000)
        d.server_address=("127.0.0.1",8001)
        with patch("mediahub.transport_diagnostics.http.client.HTTPConnection") as factory:
            conn=factory.return_value
            response=conn.getresponse.return_value
            response.status=200
            response.length=None
            def read(n):
                d.close_transport_diagnostics()
                return b"x"*n
            response.read.side_effect=read
            d.probe_transport()
            factory.assert_called_once()
            response.close.assert_called_once()
            conn.close.assert_called_once()
            self.assertFalse(d.probe_running)
            self.assertTrue(d.probe_result["gateway_health"]["sample_limited"])
            self.assertFalse(d.probe_result["gateway_health"]["complete"])
