import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from mediahub.metrics import Store


def day(n):
    return datetime(2026, 12, n, tzinfo=timezone.utc)


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "metrics.sqlite")

    def add(self, n, values, account="a", source="official"):
        self.store.observe("douyin", account, "video", day(n), values, source)

    def report(self, start=1, end=3):
        return self.store.interval("douyin", "a", "video", day(start), day(end))["metrics"]

    def test_deltas_and_missing(self):
        self.add(1, {"plays": 100, "likes": 12, "reads": None})
        self.add(3, {"plays": 150, "likes": 10, "reads": 20})
        self.add(3, {"plays": 999}, account="b")
        r = self.report()
        self.assertEqual(r["plays"]["delta"], 50)
        self.assertEqual(r["likes"]["delta"], -2)
        self.assertEqual(r["likes"]["status"], "decreased")
        self.assertIsNone(r["reads"]["delta"])
        self.assertIsNone(r["impressions"]["delta"])

    def test_no_new_observation(self):
        self.add(1, {"plays": 0})
        self.assertEqual(self.report()["plays"]["status"], "no_new_observation")

    def test_source_changed(self):
        self.add(1, {"plays": 1})
        self.add(3, {"plays": 2}, source="manual")
        self.assertEqual(self.report()["plays"]["status"], "source_changed")

    def test_idempotency_and_conflict(self):
        self.add(1, {"plays": 1})
        self.add(1, {"plays": 1})
        with self.assertRaises(ValueError):
            self.add(1, {"plays": 2})
        with self.assertRaises(ValueError):
            self.add(2, {"plays": -1})

    def test_batch_atomic_and_duplicate(self):
        from contextlib import closing
        first=("douyin","a","v1",day(1),{"plays":10},"official")
        second=("douyin","a","v2",day(1),{"plays":20},"official")
        self.store.observe_batch([first,second,first])
        with self.assertRaises(ValueError):
            self.store.observe_batch([("douyin","a","v3",day(1),{"plays":1},"official"),
                                      ("douyin","a","v1",day(1),{"plays":99},"official")])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observation").fetchone()[0],2)
            self.assertIn("observation_metric_boundary",[r[1] for r in db.execute("PRAGMA index_list(observation)")])

    def test_grouped_lookup_and_late_conflict_rollback(self):
        from contextlib import closing
        from unittest.mock import patch
        batch=[("douyin","a",f"v{i}",day(1),{"plays":i,"reads":None},"official")
               for i in range(401)]
        self.store.observe_batch(batch)
        queries=[]
        original=self.store.connect
        def traced():
            db=original()
            db.set_trace_callback(queries.append)
            return db
        with patch.object(self.store,"connect",side_effect=traced):
            self.store.observe_batch(batch+batch[:10])
        lookups=[q for q in queries if q.lstrip().startswith("WITH requested(")]
        self.assertEqual(len(lookups),3)
        with closing(self.store.connect()) as db:
            for sql in lookups:
                plan=" ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN "+sql))
                self.assertIn("SEARCH o USING INDEX",plan)
                self.assertNotIn("SCAN o",plan)
        self.assertFalse(any(q.lstrip().startswith("INSERT") for q in queries))
        new=[("douyin","a",f"new{i}",day(1),{"plays":i},"official") for i in range(160)]
        with self.assertRaises(ValueError):
            self.store.observe_batch(new+[("douyin","a","v400",day(1),{"plays":999},"official")])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observation").fetchone()[0],802)
        with self.assertRaises(ValueError):
            self.store.observe_batch([new[0],("douyin","a","new0",day(1),{"plays":2},"official")])

    def test_batched_lookup_scopes_identity_and_merges_missing_metrics(self):
        from contextlib import closing
        records=[("douyin","a","video",day(1),{"plays":1},"official"),
                 ("douyin","b","video",day(1),{"plays":2},"official"),
                 ("xhs","a","video",day(1),{"plays":3},"official"),
                 ("douyin","a","video",day(2),{"plays":4},"official")]
        self.store.observe_batch(records)
        self.store.observe_batch([*records,("douyin","a","video",day(1),{"likes":5},"official")])
        with self.assertRaises(ValueError):
            self.store.observe_batch([("douyin","a","video",day(1),{"plays":1},"manual")])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observation").fetchone()[0],5)
        self.assertEqual(self.report()["plays"]["delta"],3)
        self.assertEqual(self.report()["likes"]["start"]["value"],5)

    def test_naive_timestamp(self):
        with self.assertRaises(ValueError):
            self.store.observe("douyin", "a", "video", datetime(2026,12,1),
                               {"plays": 1}, "official")


if __name__ == "__main__":
    unittest.main()
