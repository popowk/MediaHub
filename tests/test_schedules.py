from datetime import datetime,timezone,timedelta
from pathlib import Path
from types import SimpleNamespace
import logging
import sqlite3
from contextlib import closing
import tempfile
import threading
import unittest
from unittest.mock import patch,Mock

from mediahub.schedules import Schedules,period
from mediahub.notifications import Notifications

def dt(year,month,day,hour=0,minute=0):
    return datetime(year,month,day,hour,minute,tzinfo=timezone.utc)

class ScheduleTest(unittest.TestCase):
    def test_closed_calendar_periods(self):
        start,end=period(dt(2026,12,9,2),"daily",480,540)
        self.assertEqual((start.day,end.day),(8,9))
        start,end=period(dt(2026,12,9,0),"daily",480,540)
        self.assertEqual((start.day,end.day),(7,8))
        start,end=period(dt(2026,12,7,2),"weekly",480,540)
        self.assertEqual((start.month,start.day,end.day),(11,30,7))
        start,end=period(dt(2026,12,1,2),"monthly",480,540)
        self.assertEqual((start.month,end.month),(11,12))

    def test_plan_opt_in_dedup_and_bound_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"notifications.sqlite"
            scheduler=Schedules(path)
            n=Notifications()
            n.add("ops","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh")
            plan=scheduler.create({"frequency":"daily","offset":480,"minute":540,"targets":["ops"]},n)[0]
            self.assertFalse(plan["enabled"])
            self.assertEqual(plan["targets"],["ops"])
            now=datetime.now(timezone.utc)
            future=now.replace(year=now.year+1)
            source=Path(tmp)/"creatorhub.db"
            start,end=period(future,"daily",480,540)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE accountstatsnapshot(platform TEXT,account_id INTEGER,date TEXT,follower_count INTEGER)")
                db.executemany("INSERT INTO accountstatsnapshot VALUES (?,?,?,?)",[
                    ("xhs",1,(start.date()-timedelta(days=1)).isoformat(),100),
                    ("xhs",1,start.date().isoformat(),95)])
            wb=SimpleNamespace(source=source,stop_event=threading.Event(),ai_lock=threading.Lock(),
                notify_lock=threading.Lock(),settings=Mock(),store=Mock(),history=Mock(),
                notifications=n,logger=logging.getLogger("schedule-test"))
            wb.settings.get.return_value=SimpleNamespace(model="test")
            wb.history.save.return_value={"id":"saved"}
            with patch("mediahub.schedules.catalog.accounts",return_value=[{"platform":"xhs","id":1}]), patch("mediahub.schedules.build_comparison",return_value={}), patch("mediahub.schedules.generate",return_value="report") as g, patch("mediahub.schedules.report_summary",return_value="summary"),patch("mediahub.notifications.deliver") as send:
                scheduler.tick(wb,future)
                g.assert_not_called()
                scheduler.enable(plan["id"],True)
                scheduler.tick(wb,future)
                scheduler.tick(wb,future)
                g.assert_called_once()
                self.assertEqual(g.call_args.args[0]["followers"]["delta"],-5)
                send.assert_called_once()
                self.assertEqual(scheduler.runs()[0]["status"],"completed")
                self.assertEqual(scheduler.runs()[0]["report_id"],"saved")
                n.add("ops","https://open.feishu.cn/open-apis/bot/v2/hook/ijklmnop")
                result=n.send_bound({"ops":"old-route"},"summary")
                self.assertEqual(result[0]["status"],"failed")
                send.assert_called_once()
            self.assertEqual(Schedules(path).runs()[0]["status"],"completed")

    def test_reject_invalid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            scheduler=Schedules(Path(tmp)/"n.sqlite")
            with self.assertRaises(ValueError):
                scheduler.create({"frequency":"daily","offset":9999,"minute":0},Notifications())
