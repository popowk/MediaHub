import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from mediahub.interaction_probe import InteractionProbe


class InteractionDeliveryHistoryTest(unittest.TestCase):
    def test_delivery_metadata_and_retention(self):
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            # Legacy delivery schema is migrated in place.
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("""CREATE TABLE interaction_delivery(
                    route_id TEXT NOT NULL,platform TEXT NOT NULL,account_id INTEGER NOT NULL,event_id TEXT NOT NULL,
                    category TEXT NOT NULL,target TEXT NOT NULL,stamp INTEGER NOT NULL,state TEXT NOT NULL,
                    PRIMARY KEY(route_id,platform,account_id,event_id))""")
                db.execute("INSERT INTO interaction_delivery VALUES('r','xhs',2,'legacy','likes','robot',?,'uncertain')",(now-60,))
            probe=InteractionProbe(path)
            with closing(sqlite3.connect(path)) as db,db:
                db.executemany("""INSERT INTO interaction_delivery
                    (route_id,platform,account_id,event_id,category,target,stamp,state,attempts,next_attempt,finished_at,elapsed_ms,event_time)
                    VALUES('r','xhs',1,?,'likes','robot',?,?,?,?,?,?,?)""",[
                    ("sent",now-5,"sent",2,None,now-3,200,now-20),
                    ("retry",now-10,"retry",1,now+60,now-9,100,now-40),
                    ("expired",now-8*86400,"failed",3,None,None,None,now-8*86400)])
            data=probe.delivery_history()
            self.assertEqual((data["sent"],data["retry"],data["failed"],data["uncertain"]),(1,1,0,1))
            self.assertEqual(len(data["rows"]),3)
            self.assertEqual(data["rows"][0]["delay_seconds"],17)
            self.assertEqual(data["rows"][0]["attempts"],2)
            self.assertEqual(data["rows"][1]["next_attempt"],now+60)
            self.assertIsNone(data["rows"][2]["event_time"])
            self.assertNotIn("event_id",data["rows"][0])
            self.assertNotIn("route_id",data["rows"][0])
