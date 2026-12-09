import io
import json
import logging
import socket
import sqlite3
import unittest
from urllib.error import HTTPError, URLError

from mediahub.diagnostics import describe, display, ProviderError, service_host, record


class DiagnosticsTest(unittest.TestCase):
    def test_http_status_and_known_provider_code_without_raw_body(self):
        body = json.dumps({"error":{"code":"invalid_api_key",
                                    "message":"secret-token and private message"}}).encode()
        exc = HTTPError("https://api.example.org/v1?key=secret-token",401,
                        "secret-token",{},io.BytesIO(body))
        d = describe(exc,"AI","生成报告",host=service_host(exc.url),model="example-model")
        self.assertEqual(d["http_status"],401)
        self.assertEqual(d["provider_code"],"invalid_api_key")
        self.assertEqual(d["host"],"api.example.org")
        self.assertIn("HTTP 401",display(d))
        self.assertNotIn("secret-token",json.dumps(d))
        self.assertNotIn("private message",json.dumps(d))

    def test_network_sqlite_and_json(self):
        for exc,expected in (
            (URLError(socket.gaierror(-2,"private-host")),"DNS"),
            (URLError(TimeoutError("private-url")),"超时"),
            (ConnectionRefusedError("private-url"),"连接被拒绝"),
            (sqlite3.OperationalError("database is locked"),"锁定"),
            (sqlite3.OperationalError("private SQL text"),"数据库操作失败"),
            (json.JSONDecodeError("private-text","private-body",0),"JSON"),
            (ProviderError(19021),"19021"),
        ):
            detail=describe(exc,"test","operation")
            self.assertIn(expected,display(detail))
            self.assertNotIn("private",json.dumps(detail))

    def test_stack_and_logging_no_source_or_secret(self):
        logger=logging.getLogger("test.diagnostics")
        try:
            raise RuntimeError("secret-value")
        except RuntimeError as exc:
            with self.assertLogs(logger,level="ERROR") as logs:
                detail=record(logger,exc,"Web","读取")
            self.assertTrue(detail["stack"])
            self.assertEqual(detail["stack"][-1]["file"],"test_diagnostics.py")
            self.assertNotIn("secret-value",str(logs.output))
            self.assertIn("RuntimeError",display(detail))

    def test_unbound_local_variable_diagnostic(self):
        def broken():
            if False:
                stage=None
            return stage
        try:
            broken()
        except UnboundLocalError as exc:
            detail=describe(exc,"系统维护","stage")
        self.assertEqual(detail["variable"],"stage")
        self.assertIn("赋值前",display(detail))
        unsafe=describe(UnboundLocalError("secret-token"),"test","test")
        self.assertNotIn("secret-token",json.dumps(unsafe))
