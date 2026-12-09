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

    def test_naive_timestamp(self):
        with self.assertRaises(ValueError):
            self.store.observe("douyin", "a", "video", datetime(2026,12,1),
                               {"plays": 1}, "official")


if __name__ == "__main__":
    unittest.main()
