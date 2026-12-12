"""History index migration and query-plan regressions."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mediahub.history import History


class HistoryIndexTests(unittest.TestCase):
    def test_existing_database_is_upgraded_without_changing_order_or_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"reports.sqlite"
            with closing(sqlite3.connect(path)) as db,db:
                db.executescript("""
                    CREATE TABLE reports(id TEXT PRIMARY KEY,created_at TEXT NOT NULL,
                        model TEXT NOT NULL,start TEXT NOT NULL,end TEXT NOT NULL,
                        platform TEXT NOT NULL,markdown TEXT NOT NULL,evidence TEXT NOT NULL);
                    CREATE TABLE manual_reports(id TEXT PRIMARY KEY,created_at TEXT NOT NULL,
                        start TEXT NOT NULL,end TEXT NOT NULL,platform TEXT NOT NULL,
                        evidence TEXT NOT NULL,imported INTEGER NOT NULL DEFAULT 0);
                """)
                db.executemany("INSERT INTO reports VALUES(?,?,?,?,?,?,?,?)",[
                    (str(i),"2026-01-01","model","s","e","all","report","{}") for i in range(300)])
                db.executemany("INSERT INTO manual_reports VALUES(?,?,?,?,?,?,?)",[
                    (str(i),"2026-01-01","s","e","all","{}",i%2) for i in range(300)])
            history=History(path)
            self.assertEqual([r["id"] for r in history.list(3)],["299","298","297"])
            self.assertEqual(history.get("0")["markdown"],"report")
            with closing(history.connect()) as db:
                for sql,index in [
                    ("SELECT id,created_at,model,start,end,platform FROM reports ORDER BY created_at DESC,rowid DESC LIMIT 100","reports_created"),
                    ("SELECT id FROM manual_reports WHERE imported=0 ORDER BY created_at DESC,rowid DESC LIMIT 100","manual_reports_unimported_created"),
                ]:
                    plan=" ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN "+sql))
                    self.assertIn(index,plan)
                    self.assertNotIn("TEMP B-TREE",plan)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0],300)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM manual_reports").fetchone()[0],300)
            # Reopening an existing database must remain idempotent.
            self.assertEqual(History(path).list(3),history.list(3))

    def test_cleanup_index_keeps_imported_requests_and_newest_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            history=History(Path(tmp)/"reports.sqlite")
            with closing(history.connect()) as db,db:
                db.executemany("INSERT INTO manual_reports VALUES(?,?,?,?,?,?,?)",[
                    (str(i),"2026-01-01","s","e","all","{}",i%2) for i in range(240)])
                db.execute("""DELETE FROM manual_reports WHERE imported=0 AND id NOT IN
                       (SELECT id FROM manual_reports WHERE imported=0
                        ORDER BY created_at DESC,rowid DESC LIMIT 100)""")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM manual_reports WHERE imported=1").fetchone()[0],120)
                pending=[r[0] for r in db.execute("SELECT id FROM manual_reports WHERE imported=0 ORDER BY created_at DESC,rowid DESC")]
                self.assertEqual(pending,[str(i) for i in range(238,38,-2)])
