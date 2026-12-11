import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from mediahub.followers import follower_report

class FollowersTest(unittest.TestCase):
    def test_scope_missing_and_daily_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"creatorhub.db"
            with closing(sqlite3.connect(src)) as db,db:
                db.execute("CREATE TABLE accountstatsnapshot(platform TEXT, account_id INTEGER,date TEXT,follower_count INTEGER)")
                db.executemany("INSERT INTO accountstatsnapshot VALUES (?,?,?,?)",[
                    ("xhs",1,"2026-12-01",100),("xhs",1,"2026-12-03",95),
                    ("xhs",1,"2026-12-04",999), # unfinished day, excluded
                    ("douyin",2,"2026-12-01",200),("douyin",2,"2026-12-03",0),
                    ("xhs",3,"2026-12-01",50),("xhs",3,"2026-12-02",60),
                    ("xhs",4,"2026-12-01",20),("xhs",4,"2026-12-03",30),
                    ("xhs",4,"2026-12-03",31),
                ])
            directory={("xhs","1"):{"nickname":"A"},("douyin","2"):{"nickname":"B"},
                       ("xhs","3"):{"nickname":"C"},("xhs","4"):{"nickname":"D"}}
            a=datetime(2026,12,1,16,tzinfo=timezone.utc)
            b=datetime(2026,12,3,16,tzinfo=timezone.utc)
            now=datetime(2026,12,4,1,tzinfo=timezone.utc)
            r=follower_report(src,a,b,directory,now=now)
            self.assertEqual((r["start_date"],r["end_date"]),("2026-12-01","2026-12-03"))
            self.assertEqual((r["end"],r["delta"],r["covered"],r["end_covered"]),(95,-5,1,1))
            self.assertEqual(r["total_accounts"],4)
            self.assertEqual(r["accounts"][0]["end"],None)
            self.assertEqual(r["trend"][-1],{"date":"2026-12-03","value":95,"covered":1})
            scoped=follower_report(src,a,b,directory,"xhs",keys={("xhs","3")},now=now)
            self.assertEqual(scoped["accounts"][0]["latest"],60)
            self.assertIsNone(scoped["delta"])
            self.assertIsNone(scoped["end"])
            self.assertEqual(follower_report(src,a,a+timedelta(hours=1),directory,now=now)["covered"],0)
            self.assertEqual(follower_report(Path(tmp)/"missing.db",a,b,directory,now=now)["covered"],0)
            future=follower_report(src,a,b+timedelta(days=10),directory,now=now)
            self.assertEqual(future["end_date"],"2026-12-03")
            self.assertEqual(future["end"],95)
            from mediahub.report import export_csv
            csv=export_csv({"works":[],"start":a.isoformat(),"end":b.isoformat(),"followers":r}).decode("utf-8-sig")
            self.assertIn("净增粉",csv)
            self.assertIn("xhs,1,A,2026-12-03,95,100,95,-5",csv)

    def test_latest_valid_fallback_and_future_only_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"creatorhub.db"
            with closing(sqlite3.connect(src)) as db,db:
                db.execute("CREATE TABLE accountstatsnapshot(platform TEXT, account_id INTEGER,date TEXT,follower_count INTEGER)")
                db.executemany("INSERT INTO accountstatsnapshot VALUES (?,?,?,?)",[
                    ("xhs",1,"2026-09-01",100),
                    ("xhs",1,"2026-11-31",999), # invalid calendar date
                    ("xhs",1,"2026-12-02",101),
                    ("xhs",1,"2026-12-02",102), # conflicting values
                    ("xhs",1,"2026-12-03",0), # legacy default, not a valid observation
                    ("xhs",1,"2026-12-04",999), # unfinished day
                    ("xhs",2,"2026-12-01",80),
                    ("xhs",2,"2026-12-03",90),
                    ("xhs",3,"2026-12-03",0),
                ])
            directory={("xhs",str(i)):{} for i in range(1,4)}
            a=datetime(2026,12,1,16,tzinfo=timezone.utc)
            b=datetime(2026,12,3,16,tzinfo=timezone.utc)
            now=datetime(2026,12,4,1,tzinfo=timezone.utc)
            r=follower_report(src,a,b,directory,now=now)
            stale,fresh,unknown=r["accounts"]
            self.assertEqual((stale["latest_date"],stale["latest"]),("2026-09-01",100))
            self.assertIsNone(stale["end"])
            self.assertIsNone(stale["delta"])
            self.assertEqual((fresh["end"],fresh["delta"]),(90,10))
            self.assertIsNone(unknown["latest"])
            self.assertIsNone(unknown["latest_date"])
            self.assertEqual((r["end"],r["delta"],r["end_covered"],r["covered"]),(90,10,1,1))
            self.assertEqual(r["trend"][-1],{"date":"2026-12-03","value":90,"covered":1})
            future=follower_report(src,a+timedelta(days=10),b+timedelta(days=10),directory,now=now)
            self.assertIsNone(future["end"])
            self.assertIsNone(future["delta"])
            self.assertEqual(future["end_covered"],0)
            self.assertEqual(future["trend"],[])
            self.assertEqual(future["accounts"][1]["latest"],90)

    def test_current_account_count_is_separate_from_completed_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            a=datetime(2026,12,1,16,tzinfo=timezone.utc)
            b=datetime(2026,12,3,16,tzinfo=timezone.utc)
            directory={("xhs","1"):{"follower_count":123},("xhs","2"):{"follower_count":0}}
            r=follower_report(Path(tmp)/"missing.db",a,b,directory,now=b)
            self.assertEqual(r["accounts"][0]["current_account_count"],123)
            self.assertIsNone(r["accounts"][1]["current_account_count"])
            self.assertIsNone(r["accounts"][0]["latest"])
            self.assertIsNone(r["end"])
            self.assertIsNone(r["delta"])
