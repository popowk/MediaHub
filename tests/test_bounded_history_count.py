"""Bound local history counting while retaining exact freshness decisions."""
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from mediahub.inbox_sync import InboxSync


class BoundedHistoryCountTests(unittest.TestCase):
    def test_count_threshold_and_exact_latest_match_full_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"source.sqlite"
            now=int(time.time())
            with closing(sqlite3.connect(path)) as db,db:
                db.executescript("""
                    CREATE TABLE dmconversation(id INTEGER PRIMARY KEY,account_id INTEGER,platform TEXT,conv_id TEXT,last_time INTEGER);
                    CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,account_id INTEGER,platform TEXT,conv_id TEXT,msg_id TEXT,create_time INTEGER);
                    CREATE INDEX message_conversation ON dmmessage(conv_id);
                """)
                db.executemany("INSERT INTO dmconversation VALUES(?,?,?,?,?)",[
                    (1,1,"douyin","large",now),(2,1,"douyin","small",now),
                    (3,1,"douyin","empty",now),(4,2,"douyin","large",now),
                    (5,1,"xhs","large",now),(6,1,"douyin","old",now-8*86400)])
                rows=[(1,"douyin","large",str(i),now-2000+i) for i in range(2000)]
                rows.extend((1,"douyin","small",str(i),now-100+i) for i in range(9))
                rows.extend([(1,"douyin","small","last:small",now+50),
                             (1,"douyin","empty","last:empty",now+50),
                             (2,"douyin","large","other",now+100),
                             (1,"xhs","large","other",now+100)])
                db.executemany("INSERT INTO dmmessage(account_id,platform,conv_id,msg_id,create_time) VALUES(?,?,?,?,?)",rows)
                full={r[0]:(r[1],r[2]) for r in db.execute("""
                    SELECT conv_id,COUNT(*),MAX(create_time) FROM dmmessage
                    WHERE account_id=1 AND platform='douyin' AND msg_id NOT LIKE 'last:%'
                    GROUP BY conv_id""")}
            results=InboxSync().history_candidates(SimpleNamespace(source=path),{"id":1,"platform":"douyin"})
            self.assertEqual({r["conv_id"] for r in results},{"large","small","empty"})
            for r in results:
                count,newest=full.get(r["conv_id"],(0,None))
                self.assertEqual((r["known"],r["newest"]),(min(10,count),newest))
                self.assertEqual(r["known"]<10 or (r["newest"] or 0)<r["last_time"],
                                 count<10 or (newest or 0)<r["last_time"])
