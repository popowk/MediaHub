import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mediahub.access import Access
from mediahub.logs import Logs
from mediahub.autostart import launch_plist


class AccessLogsTest(unittest.TestCase):
    def test_local_default_and_lan_validation(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertFalse(Access.from_env().lan)
        for host in ("0.0.0.0","8.8.8.8","127.0.0.1","192.168.1.10"):
            with patch.dict(os.environ,{"MEDIAHUB_LAN_HOST":host},clear=True):
                with self.assertRaises(ValueError):
                    Access.from_env()
        access = Access("192.168.1.10","cert","key","long-secure-password")
        self.assertFalse(access.authenticated(None))
        self.assertFalse(access.authenticated("Basic invalid"))
        good = base64.b64encode(b"admin:long-secure-password").decode()
        self.assertTrue(access.authenticated("Basic "+good))
        self.assertEqual(access.origin(8001),"https://192.168.1.10:8001")

    def test_log_filter_and_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            active=root/"workbench.log"
            active.write_text("2026 INFO sync done\n2026 ERROR incident=abc\n",encoding="utf-8")
            old=root/"workbench.log.1"
            old.write_text("old",encoding="utf-8")
            os.utime(old,(1,1))
            deep=root/"workbench.log.12"
            deep.write_text("2026 ERROR deep rotation",encoding="utf-8")
            ignored=root/"workbench.log.21"
            ignored.write_text("must not be read",encoding="utf-8")
            (root/"secret.txt").write_text("secret",encoding="utf-8")
            logs=Logs(root)
            self.assertEqual(logs.read("abc","ERROR"),["2026 ERROR incident=abc"])
            self.assertEqual(logs.read("deep","ERROR"),["2026 ERROR deep rotation"])
            self.assertNotIn(ignored,logs.files())
            self.assertEqual(logs.prune(),1)
            self.assertTrue(active.exists())
            self.assertTrue((root/"secret.txt").exists())

    def test_log_read_stops_at_limit_and_ignores_partial_tail_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            active=root/"workbench.log"
            active.write_bytes(b"x"*1048576+b" ERROR truncated\n2026 INFO first\n2026 ERROR last\n")
            old=root/"workbench.log.1"
            old.write_text("2026 ERROR old\n",encoding="utf-8")
            os.utime(old,(1,1))
            logs=Logs(root)
            self.assertEqual(logs.read(limit=1),["2026 ERROR last"])
            self.assertEqual(logs.read(level="ERROR"),["2026 ERROR last","2026 ERROR old"])
            self.assertEqual(logs.read("truncated"),[])

    def test_login_plist(self):
        root=Path("/test/mediahub")
        p=launch_plist(root,"python3")
        self.assertEqual(p["ProgramArguments"],["python3",str(root/"launch.py"),"--tray","--no-open"])
        self.assertTrue(p["RunAtLoad"])

    def test_detailed_log_filter_and_redacted_fields(self):
        import json
        from unittest.mock import Mock
        from mediahub.diagnostics import task_detail
        logger=Mock()
        task_detail(logger,"comment_collect","finished",platform="douyin",account_id=1,
                    work_id=7,elapsed_ms=123,fetched=2,added=1,source="api",state="collected",
                    cookie="secret-cookie",token="secret-token",body="customer text",http_status=200,incident="abcdef123456")
        args=logger.info.call_args.args
        data=json.loads(args[1])
        self.assertEqual(data,{"task":"comment_collect","stage":"finished","account_id":1,
            "work_id":7,"elapsed_ms":123,"fetched":2,"added":1,"http_status":200,
            "platform":"douyin","source":"api","state":"collected","incident":"abcdef123456"})
        self.assertNotIn("secret",args[1])
        logger.reset_mock()
        task_detail(logger,"comment_collect","finished",source="secret-token",elapsed_ms=True)
        self.assertEqual(json.loads(logger.info.call_args.args[1]),{"task":"comment_collect","stage":"finished"})
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            normal="2026 INFO sync done"
            detail="2026 INFO detail "+args[1]
            failure='2026 ERROR failure {"incident":"abcdef123456","stack":[{"file":"inbox_sync.py","line":42}]}'
            unrelated='2026 ERROR failure {"incident":"111111111111","stack":[]}'
            trace='2026 WARNING HTTP trace {"status":502}'
            (root/"workbench.log").write_text("\n".join((normal,failure,detail,unrelated,trace))+"\n",encoding="utf-8")
            logs=Logs(root)
            self.assertEqual(logs.read(mode="normal"),[trace,unrelated,failure,normal])
            self.assertEqual(logs.read(mode="detail"),[trace,unrelated,detail,failure])
            self.assertEqual(logs.read("douyin","INFO",mode="detail"),[detail])
            self.assertEqual(logs.read(mode="detail",task="comment_collect",level="ERROR"),[failure])
            self.assertEqual(logs.read(mode="detail",task="comment_collect"),[detail,failure])
            self.assertEqual(logs.read(mode="detail",task="dm_collect"),[])
            self.assertEqual(logs.read(mode="all"),[trace,unrelated,detail,failure,normal])
            self.assertEqual(logs.read(mode="all",task="comment_collect"),[detail,failure])
            with self.assertRaises(ValueError):
                logs.read(mode="invalid")
            with self.assertRaises(ValueError):
                logs.read(mode="detail",task="unknown")
            with self.assertRaises(ValueError):
                logs.read(mode="normal",task="comment_collect")

    def test_runtime_markers_are_visible_in_detailed_logs_without_secrets(self):
        import json
        from unittest.mock import Mock
        from mediahub.diagnostics import runtime_detail
        logger=Mock()
        runtime_detail(logger,version="0.1.644-dev",revision="a"*40,
                       patches={"channels_comments":"applied","douyin_ws":"secret-cookie","bad_key":"private"})
        data=json.loads(logger.info.call_args.args[1])
        self.assertEqual(data["mediahub_version"],"0.1.644-dev")
        self.assertEqual(data["patches"],{"channels_comments":"applied","douyin_ws":"unknown"})
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            line="2026 INFO runtime detail "+logger.info.call_args.args[1]
            (root/"workbench.log").write_text(line+"\n",encoding="utf-8")
            self.assertEqual(Logs(root).read(mode="detail"),[line])


class LogLimitTest(unittest.TestCase):
    def test_web_default_and_custom_windows_are_bounded_without_pruning(self):
        from mediahub.logs import Logs, page_limit
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"workbench.log"
            path.write_text("".join(f"2026 INFO entry-{i}\n" for i in range(2100)),encoding="utf-8")
            logs=Logs(Path(tmp))
            self.assertEqual(len(logs.read()),1000)
            self.assertEqual(len(logs.read(limit=page_limit("300"))),300)
            self.assertEqual(len(logs.read(limit=page_limit("999999"))),2000)
            self.assertEqual(page_limit("garbage"),1000)
            self.assertEqual(logs.read(limit=page_limit("1")),["2026 INFO entry-2099"])
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()),2100)
