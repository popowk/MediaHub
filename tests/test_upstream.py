import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from mediahub.metrics import Store
from mediahub.upstream import sync


class UpstreamTest(unittest.TestCase):
    def test_xhs_alternate_requires_exact_metadata_and_one_creator_id(self):
        from mediahub.report import build_report
        from mediahub.work_labels import WorkLabels
        from mediahub.local_report import generate
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"creator.db"
            store=Store(Path(tmp)/"metrics.db")
            start=datetime(2024,1,1,tzinfo=timezone.utc)
            end=datetime(2024,1,5,tzinfo=timezone.utc)
            first="650000000000000034010001"
            other="650000000000000234010002"
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("""CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform,account_id,item_id,
                    desc,media_type,cover_url,create_time,like_count,comment_count,collect_count,share_count,
                    play_count,status,fetched_at)""")
                for n,ident in enumerate([first,other]):
                    db.execute("""INSERT INTO accountwork VALUES(NULL,'xhs',1,?,'原始标题','video',
                        ?,1704067200,5,0,0,0,0,'','2024-01-02 00:00:00')""",
                        (ident,f"https://sns.xhscdn.com/{n}/spectrum/unique0123456789abcdef!webp"))
            def read():
                sync(source,store.path)
                return build_report(store,start,end)
            self.assertEqual(read()["work_count"],2)
            store.observe("xhs","1",first,start,{"reads":0},"xhs_creator_note_manager")
            report=read()
            self.assertEqual([w["item_id"] for w in report["works"]],[first])
            self.assertEqual(sum(w["publication_state"]=="superseded" for w in WorkLabels(store).list_works(source)),1)
            self.assertEqual(generate(report,SimpleNamespace(source=source,store=store)).count("#### 《原始标题》"),1)
            for col,val in [("account_id",2),("desc","另一个标题"),("create_time",1704067201),("cover_url","")]:
                with closing(sqlite3.connect(source)) as db,db:
                    previous=db.execute(f"SELECT {col} FROM accountwork WHERE item_id=?",(other,)).fetchone()[0]
                    db.execute(f"UPDATE accountwork SET {col}=? WHERE item_id=?",(val,other))
                isolated=Store(Path(tmp)/(col+".db"))
                isolated.observe("xhs","1",first,start,{"reads":1},"xhs_creator_note_manager")
                sync(source,isolated.path)
                self.assertEqual(build_report(isolated,start,end)["work_count"],2)
                with closing(sqlite3.connect(source)) as db,db:
                    db.execute(f"UPDATE accountwork SET {col}=? WHERE item_id=?",(previous,other))
            store.observe("xhs","1",other,start,{"reads":11},"xhs_creator_note_manager")
            self.assertEqual(read()["work_count"],2)

    def test_pending_publication_rechecks_fetch_and_hides_legacy_observations(self):
        from mediahub.report import build_report
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.db"
            destination=Path(tmp)/"metrics.db"
            store=Store(destination)
            begin=datetime(2024,1,1,tzinfo=timezone.utc)
            end=datetime(2024,1,5,tzinfo=timezone.utc)
            with closing(sqlite3.connect(source)) as db,db:
                db.executescript("""
                  CREATE TABLE accountwork(platform,account_id,item_id,fetched_at,create_time,status,
                                          play_count,like_count,comment_count,share_count,collect_count);
                  INSERT INTO accountwork VALUES
                   ('douyin',1,'s','2024-01-01 00:00:00',1704153600,'',99,2,1,1,1),
                   ('douyin',1,'c','2024-01-01 00:00:00',0,'已取消预约',777,2,1,1,1),
                   ('douyin',1,'normal','2024-01-01 00:00:00',1704067200,'',7,2,1,1,1),
                   ('douyin',1,'undated','2024-01-01 00:00:00',0,'',555,2,1,1,1),
                   ('douyin',2,'s','2024-01-01 00:00:00',4102444800,'',88,2,1,1,1);
                """)
            store.observe("douyin","1","s",begin,{"plays":99},"creatorhub_accountwork")
            self.assertEqual(sync(source,destination)["processed"],2)
            report=build_report(store,begin,end,account_keys={("douyin","1")})
            self.assertEqual((report["unconfirmed_count"],report["work_count"],report["totals"]["plays"]["end"]),(1,1,7))
            self.assertEqual(build_report(store,begin,end)["scheduled_count"],1)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("UPDATE accountwork SET play_count=123,fetched_at='2024-01-03 00:00:00' WHERE item_id='s' AND account_id=1")
            self.assertEqual(sync(source,destination)["processed"],3)
            report=build_report(store,begin,end,platform="douyin",account="1")
            self.assertEqual((report["scheduled_count"],report["totals"]["plays"]["end"]),(0,130))
            work=next(w for w in report["works"] if w["item_id"]=="s")
            self.assertIsNone(work["metrics"]["plays"]["start"])
            self.assertIsNone(work["metrics"]["plays"]["delta"])

    def test_ks_partial_metrics_do_not_redate_omitted_values(self):
        from mediahub.report import build_report
        from mediahub.xhs_stats_patch import save_ks_partial
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"metrics.db")
            begin=datetime(2024,1,1,tzinfo=timezone.utc)
            finish=datetime(2024,1,2,tzinfo=timezone.utc)
            store.observe("kuaishou","3","w",begin,{"plays":2,"likes":10},"creatorhub_accountwork")
            saved=save_ks_partial(3,finish.replace(tzinfo=None),[{"item_id":"w","play_count":73}],store.path)
            self.assertEqual(saved,1)
            work=build_report(store,begin,finish)["works"][0]
            self.assertEqual(work["metrics"]["plays"]["end"],73)
            self.assertEqual(work["metrics"]["plays"]["status"],"source_changed")
            self.assertIsNone(work["metrics"]["plays"]["delta"])
            self.assertEqual(work["metrics"]["likes"]["end"],10)
            self.assertEqual(work["metrics"]["likes"]["end_at"],work["metrics"]["likes"]["start_at"])
            later=datetime(2024,1,3,tzinfo=timezone.utc)
            save_ks_partial(3,later,[{"item_id":"w","like_count":11}],store.path)
            newer=build_report(store,begin,later)["works"][0]["metrics"]
            self.assertEqual((newer["plays"]["end"],newer["likes"]["end"]),(73,11))
            store.creator_publications(3,{"w":"scheduled"})
            self.assertEqual(build_report(store,begin,later)["work_count"],0)
            store.creator_publications(3,{"w":"cancelled"})
            self.assertEqual(build_report(store,begin,later)["work_count"],0)
            store.creator_publications(4,{"w":"published"})
            self.assertEqual(build_report(store,begin,later)["work_count"],0)
            store.creator_publications(3,{"w":"published"})
            self.assertEqual(build_report(store,begin,later)["work_count"],1)

    def test_read_only_sync_and_missing_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "upstream.db"
            destination = Path(tmp) / "metrics.db"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE accountwork (platform TEXT, account_id INTEGER, "
                           "item_id TEXT, fetched_at TEXT, play_count INTEGER, "
                           "like_count INTEGER, comment_count INTEGER, share_count INTEGER, "
                           "collect_count INTEGER, raw_json TEXT)")
                db.execute("INSERT INTO accountwork VALUES "
                           "('douyin', 1, 'v1', '2026-12-01 00:00:00', 100, 0, 5, 0, 0, 'secret')")
            original = source.read_bytes()
            self.assertEqual(sync(source, destination)["processed"], 1)
            self.assertEqual(sync(source, destination)["processed"], 1)
            cache={}
            self.assertEqual(sync(source,destination,cache=cache)["reused"],0)
            self.assertEqual(sync(source,destination,cache=cache)["reused"],1)
            with closing(sqlite3.connect(destination)) as db,db:
                db.execute("DELETE FROM observation")
            self.assertEqual(sync(source,destination,cache=cache)["reused"],0)
            self.assertEqual(source.read_bytes(), original)
            with closing(Store(destination).connect()) as db:
                data = dict(db.execute("SELECT metric, value FROM observation").fetchall())
                self.assertEqual(data["plays"], 100)
                self.assertIsNone(data["likes"])
                self.assertEqual(data["comments"], 5)
            self.assertNotIn(b"secret", destination.read_bytes())
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("INSERT INTO accountwork VALUES ('xhs',2,'x1','2026-12-01 00:00:00',999,4,0,0,0,'secret')")
            sync(source,destination)
            store=Store(destination)
            with closing(store.connect()) as db:
                self.assertIsNone(db.execute("SELECT value FROM observation WHERE platform='xhs' AND metric='plays'").fetchone())
            # Legacy values remain in history but cannot pollute comparative reports.
            store.observe("xhs","2","x1",datetime(2026,12,1,tzinfo=timezone.utc),
                          {"plays":999},"creatorhub_accountwork")
            from mediahub.report import build_report
            report=build_report(store,datetime(2026,11,30,tzinfo=timezone.utc),datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(report["totals"]["plays"]["end"],100)
            for day,reads,exposure in ((1,100,700),(2,140,950)):
                store.observe("xhs","2","x1",datetime(2026,12,day,tzinfo=timezone.utc),
                              {"reads":reads,"impressions":exposure},"xhs_creator_note_manager")
            report=build_report(store,datetime(2026,12,1,tzinfo=timezone.utc),datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(report["totals"]["reads"]["delta"],40)
            self.assertEqual(report["totals"]["impressions"]["delta"],250)
            self.assertEqual(report["rankings"]["reads"]["rows"][0]["value"],40)
            self.assertEqual(report["rankings"]["impressions"]["rows"][0]["value"],250)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("UPDATE accountwork SET fetched_at='2026-12-02 00:00:00', play_count=150")
            sync(source, destination)
            result = Store(destination).interval(
                "douyin", "1", "v1", datetime(2026,12,1,tzinfo=timezone.utc),
                datetime(2026,12,2,tzinfo=timezone.utc))
            self.assertEqual(result["metrics"]["plays"]["delta"], 50)


if __name__ == "__main__":
    unittest.main()
