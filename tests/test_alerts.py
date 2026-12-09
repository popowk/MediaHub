from datetime import datetime,timedelta,timezone
import logging
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
from mediahub.alerts import Alerts,evaluate,boundary
from mediahub.metrics import Store

def day(n):
    return datetime(2026,12,n,tzinfo=timezone.utc)

class AlertsTest(unittest.TestCase):
    def test_matching_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            plan={"metric":"plays","platform":"douyin","account_id":1,"minimum":100,"threshold":50}
            for n,v in [(1,100),(2,300),(3,350)]:
                store.observe("douyin","1","work",day(n),{"plays":v},"same")
            self.assertEqual(evaluate(store,day(3),plan)["percent"],-75.0)
            self.assertEqual(evaluate(store,day(3),plan)["status"],"alert")
            store.observe("douyin","1","missing",day(3),{"plays":None},"same")
            self.assertEqual(evaluate(store,day(3),plan)["status"],"insufficient")
            self.assertEqual(boundary(day(3),480),day(3)-timedelta(hours=8))

    def test_opt_in_and_once_per_day_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            store=Store(root/"m.db")
            for n,v in [(1,100),(2,300),(3,350)]:
                store.observe("douyin","1","work",day(n),{"plays":v},"same")
            notifications=Mock()
            notifications.bind_report_targets.return_value={"group":"route"}
            notifications.send_bound.return_value=[{"name":"group","status":"sent"}]
            wb=SimpleNamespace(source=root/"source.db",store=store,notifications=notifications,
                               stop_event=threading.Event(),logger=logging.getLogger("alerts-test"))
            alerts=Alerts(root/"state.db")
            payload={"account_id":1,"metric":"plays","minimum":100,"threshold":50,"offset":0,"targets":["group"]}
            with patch("mediahub.alerts.catalog.accounts",return_value=[{"id":1,"platform":"douyin"}]):
                alerts.create(payload,wb,now=day(2))
            alerts.tick(wb,day(3)+timedelta(minutes=31))
            alerts.tick(wb,day(3)+timedelta(minutes=32))
            notifications.send_bound.assert_called_once()
            self.assertEqual(alerts.public()["runs"][0]["status"],"sent")
            self.assertEqual(alerts.public()["plans"][0]["targets"],["group"])
            Alerts(root/"state.db").tick(wb,day(3)+timedelta(hours=1))
            notifications.send_bound.assert_called_once()
