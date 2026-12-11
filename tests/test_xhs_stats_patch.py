import asyncio
from contextlib import closing
import unittest
from mediahub.xhs_stats_patch import _xhs_metric_count, enrich_xhs_work_metrics, note_metrics, save_xhs_observations
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from mediahub.metrics import Store

class XhsMetricCountTest(unittest.TestCase):
    def test_units_and_missing(self):
        self.assertEqual(_xhs_metric_count(120),120)
        self.assertEqual(_xhs_metric_count("1.2万+"),12000)
        self.assertEqual(_xhs_metric_count("2.5亿"),250000000)
        self.assertEqual(_xhs_metric_count("3.4w"),34000)
        self.assertEqual(_xhs_metric_count("暂无"),None)
        self.assertEqual(_xhs_metric_count(None),None)
        for invalid in (-1, float("nan"), float("inf"), True, "1e50", "999999999999999999999", "bad"):
            self.assertIsNone(_xhs_metric_count(invalid))

    def test_creator_manager_enriches_matching_notes_only(self):
        async def fetcher(*args,**kwargs):
            return ([
                {"noteId":"n1","viewCount":"1.2万"},
                {"note_id":"n2","stat":{"readCount":321}},
                {"noteId":"n3"},
            ],"")
        items=[{"item_id":"n1","play_count":0},{"item_id":"n2","play_count":0},
               {"item_id":"n3","play_count":0},{"item_id":"missing","play_count":17}]
        result=asyncio.run(enrich_xhs_work_metrics(items,fetcher,object(),object(),creator_login=True))
        self.assertEqual([x["play_count"] for x in result],[12000,321,0,17])

    def test_reads_and_exposure_are_independent(self):
        self.assertEqual(note_metrics({"impression": 500}), {"impressions":500})
        self.assertEqual(note_metrics({"readCount":0,"viewCount":99,"stat":{"impressionCount":700}}),
                         {"reads":0,"impressions":700})
        self.assertEqual(note_metrics({"readCount":"—","stat":{"readCount":10}}),{"reads":10})
        async def fetcher(*args, **kwargs):
            return [{"noteId":"n","impression":500},{"noteId":"m","readCount":50}],""
        seen={}
        rows=[{"item_id":"n","play_count":0},{"item_id":"m","play_count":0}]
        asyncio.run(enrich_xhs_work_metrics(rows,fetcher,object(),object(),creator_login=True,observations=seen))
        self.assertEqual([r["play_count"] for r in rows],[0,50])
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"metrics.sqlite"
            save_xhs_observations(5,seen,path)
            with closing(Store(path).connect()) as db:
                data=[tuple(row) for row in db.execute("SELECT item_id, metric, value FROM observation ORDER BY item_id")]
            self.assertEqual(data,[("m","reads",50),("n","impressions",500)])

    def test_does_not_open_creator_center_without_creator_login(self):
        async def fail(*args,**kwargs):
            raise AssertionError("must not open Creator Center")
        items=[{"item_id":"n1","play_count":0}]
        result=asyncio.run(enrich_xhs_work_metrics(items,fail,object(),object(),creator_login=False))
        self.assertEqual(result,items)

if __name__=="__main__":
    unittest.main()
