import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import closing
from unittest.mock import Mock,patch
from mediahub.channels_login_alerts import ChannelLoginAlerts,record_logout


class ChannelsLoginAlertTests(unittest.TestCase):
    def test_persistent_dedup_and_verified_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            source=Path(tmp)/"creator.db"
            source.touch()
            monitor=ChannelLoginAlerts(path)
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("CREATE TABLE inbox_poll_account(account_id INTEGER,platform TEXT,result TEXT)")
            wb=SimpleNamespace(source=source,stop_event=threading.Event(),notifications=Mock(),logger=Mock())
            wb.notifications.routes.return_value={"all":{"route_id":"r","platform":"","account":""},
                "other":{"route_id":"other","platform":"xhs","account":""}}
            wb.notifications.route_target.return_value={"url":"fixture"}
            account={"id":1,"status":"active","alias":"测试账号"}
            def poll(state,stamp):
                with closing(sqlite3.connect(path)) as db,db:
                    db.execute("DELETE FROM inbox_poll_account")
                    db.execute("INSERT INTO inbox_poll_account VALUES(1,'shipinhao',?)",(json.dumps({"state":state,"finished":stamp}),))
            with patch("mediahub.channels_login_alerts.catalog.accounts",return_value=[account]),patch(
                    "mediahub.channels_login_alerts.deliver") as send,patch(
                    "mediahub.channels_login_alerts.time.time",return_value=100):
                poll("upstream_error",90)
                monitor.tick(wb)
                send.assert_not_called()
                record_logout(path,1)
                monitor.tick(wb)
                self.assertEqual(send.call_count,1)
                self.assertIn("测试账号",send.call_args.args[1])
                ChannelLoginAlerts(path).tick(wb)
                self.assertEqual(send.call_count,1)
                poll("collected",101)
                monitor.tick(wb)
                account["status"]="invalid"
                monitor.tick(wb)
                self.assertEqual(send.call_count,2)
                account["status"]="active"
                poll("collected",102)
                monitor.tick(wb)
                poll("login_required",103)
                monitor.tick(wb)
                self.assertEqual(send.call_count,3)
                poll("upstream_error",104)
                monitor.tick(wb)
                poll("login_required",105)
                monitor.tick(wb)
                self.assertEqual(send.call_count,3)
