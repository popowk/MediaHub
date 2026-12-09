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
