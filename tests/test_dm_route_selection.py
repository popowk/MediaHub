"""Bound per-route candidate selection without changing fair ordering."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mediahub.dm_queue import DMQueue
from mediahub.notifications import Notifications


class BoundedRouteSelectionTests(unittest.TestCase):
    def test_bounded_prefixes_match_previous_window_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.db")
            notifications=Notifications()
            for name in ("a","b","c"):
                notifications.add(name,"https://open.feishu.cn/open-apis/bot/v2/hook/"+name+"bcdefgh",dm_enabled=True)
            routes=notifications.routes()
            now=2000
            with closing(queue.connect()) as db,db:
                for name,n in (("a",3000),("b",17),("c",6)):
                    db.executemany("""INSERT INTO dm_delivery
                        (route_id,event_id,target,platform,account,event_time,status,due_at)
                        VALUES(?,?,?,?,?,?,?,?)""",
                        [(routes[name]["route_id"],str(i),name,"xhs","1",1000+i//3,
                          "sent" if i%11==0 else "pending",3000 if i%7==0 else 0)
                         for i in range(n)])
                plan=" ".join(r[3] for r in db.execute("""EXPLAIN QUERY PLAN SELECT * FROM dm_delivery INDEXED BY dm_pending_route_order
                    WHERE status='pending' AND route_id=? AND due_at<=?
                    ORDER BY event_time,rowid LIMIT ?""",(routes["a"]["route_id"],now,10)))
                self.assertIn("dm_pending_route_order",plan)
                self.assertNotIn("TEMP B-TREE",plan)
            for excluded in (set(),{routes["b"]["url"]}):
                eligible=[r["route_id"] for r in routes.values() if r["url"] not in excluded]
                for limit in (1,2,10,30):
                    with closing(queue.connect()) as db:
                        marks=",".join("?" for _ in eligible)
                        old=db.execute(f"""WITH ranked AS (
                            SELECT *, ROW_NUMBER() OVER (PARTITION BY route_id ORDER BY event_time,rowid) AS route_rank
                            FROM dm_delivery WHERE status='pending' AND due_at<=? AND route_id IN ({marks}))
                            SELECT * FROM ranked ORDER BY route_rank,event_time,route_id LIMIT ?""",
                            (now,*eligible,limit)).fetchall()
                    expected={}
                    for row in old:
                        expected.setdefault(routes[row["target"]]["url"],[]).append(row)
                    for rows in expected.values():
                        rows.sort(key=lambda r:r["event_time"])
                    with patch("mediahub.dm_queue.time.time",return_value=now):
                        actual=queue._ready_batches(notifications,limit,excluded)
                    keys=lambda batches:{url:[(r["route_id"],r["event_id"]) for r in rows] for url,rows in batches.items()}
                    self.assertEqual(keys(actual),keys(expected))
            self.assertEqual(DMQueue(queue.path).list(1),queue.list(1))
