import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from mediahub.metrics import Store
from mediahub.work_labels import WorkLabels

class WorkLabelsTest(unittest.TestCase):
    def test_local_labels_group_filter_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            dbpath=root/"upstream.db"
            with closing(sqlite3.connect(dbpath)) as db,db:
                db.executescript("""
                    CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT,media_type TEXT,create_time INTEGER,fetched_at TEXT,status TEXT,play_count INTEGER,like_count INTEGER,comment_count INTEGER,share_count INTEGER,collect_count INTEGER);
                    INSERT INTO accountwork VALUES(1,'douyin',1,'video1','camera','video',100,'2026-12-09','',20,2,0,0,0);
                    INSERT INTO accountwork VALUES(2,'xhs',2,'video2','camera xhs','video',101,'2026-12-09','',30,3,0,0,0);
                    INSERT INTO accountwork VALUES(3,'youtube',3,'video3','other','video',102,'2026-12-09','',40,4,0,0,0);
                """)
            store=Store(root/"metrics.sqlite")
            labels=WorkLabels(store)
            def save(platform,account,item,tags,group):
                return labels.save(dbpath,{"platform":platform,"account_id":account,"item_id":item,"tags":tags,"content_group":group})
            save("douyin",1,"video1",["监控","产品","产品"],"产品演示")
            save("xhs",2,"video2",["监控"],"产品演示")
            self.assertEqual(labels.get("douyin",1,"video1")["tags"],["产品","监控"])
            self.assertEqual(len(labels.group(dbpath,"产品演示")["rows"]),2)
            self.assertEqual(len(labels.list_works(dbpath,tag="产品")),1)
            self.assertEqual(len(labels.list_works(dbpath,platform="xhs",group="产品演示")),1)
            self.assertEqual(len(labels.list_works(dbpath,search="camera")),2)
            self.assertEqual(WorkLabels(store).options()["groups"],["产品演示"])
            with self.assertRaises(ValueError):
                save("douyin",1,"missing",[],"")
            with self.assertRaises(ValueError):
                save("douyin",1,"video1",["x"*41],"")
            save("douyin",1,"video1",[],"")
            self.assertEqual(labels.get("douyin",1,"video1"),{"tags":[],"content_group":""})
            self.assertEqual(len(labels.group(dbpath,"产品演示")["rows"]),1)
            with closing(sqlite3.connect(dbpath)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM accountwork").fetchone()[0],3)

    def test_metric_sort_applies_before_pagination_and_unknowns_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"upstream.db"
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT,media_type TEXT,create_time INTEGER,fetched_at TEXT,status TEXT,play_count INTEGER,like_count INTEGER,comment_count INTEGER,share_count INTEGER,collect_count INTEGER)")
                db.executemany("INSERT INTO accountwork VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",[
                    (n,"douyin",1,str(n),"test","video",n,"2026-12-09","",
                     9999 if n==1 else None if n==2 else 0 if n==3 else n,
                     n,0,0,0) for n in range(1,106)])
            labels=WorkLabels(Store(root/"metrics.sqlite"))
            first=labels.list_works(source,sort="plays")
            self.assertEqual(first[0]["item_id"],"1")
            self.assertEqual(first[1]["item_id"],"105")
            self.assertEqual(len(first),101)
            second=labels.list_works(source,sort="plays",offset=100)
            self.assertEqual(len(second),5)
            self.assertEqual({r["item_id"] for r in second[-2:]},{"2","3"})
            self.assertEqual(labels.list_works(source,sort="likes")[0]["item_id"],"105")
            self.assertEqual(labels.list_works(source,sort="oldest")[0]["item_id"],"1")
            with self.assertRaises(ValueError):
                labels.list_works(source,sort="w.id; DROP TABLE accountwork")

    def test_xhs_catalog_uses_verified_metric_not_legacy_play_field(self):
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"upstream.db"
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT,media_type TEXT,create_time INTEGER,fetched_at TEXT,status TEXT,play_count INTEGER,like_count INTEGER,comment_count INTEGER,share_count INTEGER,collect_count INTEGER)")
                db.executemany("INSERT INTO accountwork VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",[
                    (n,platform,account,item,"test","video",n,"2026-12-09","",legacy,0,0,0,0)
                    for n,platform,account,item,legacy in [(1,"xhs",1,"same",9999),(2,"xhs",2,"same",8888),
                    (3,"xhs",1,"missing",7777),(4,"douyin",1,"other",30)]])
            store=Store(root/"metrics.sqlite")
            now=datetime.now(timezone.utc)
            store.observe("xhs","1","same",now,{"reads":42,"plays":0,"impressions":120},"creator")
            from datetime import timedelta
            store.observe("xhs","1","same",now+timedelta(seconds=1),{"plays":9999},"creatorhub_accountwork")
            store.observe("xhs","2","same",now,{"reads":3,"plays":100},"creator")
            labels=WorkLabels(store)
            rows=labels.list_works(source,sort="plays")
            self.assertEqual([r["observed_plays"] for r in rows],[100,30,0,None])
            self.assertEqual([r["observed_reads"] for r in labels.list_works(source,sort="reads")],[42,3,None,None])
            row=labels.list_works(source,platform="xhs",account="1",search="same")[0]
            self.assertEqual((row["observed_plays"],row["observed_reads"]),(0,42))
            self.assertEqual(row["observed_impressions"],120)
