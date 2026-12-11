import asyncio
import unittest
from mediahub.xhs_stats_patch import _xhs_metric_count, enrich_xhs_work_metrics

class XhsMetricCountTest(unittest.TestCase):
    def test_units_and_missing(self):
        self.assertEqual(_xhs_metric_count(120),120)
        self.assertEqual(_xhs_metric_count("1.2万+"),12000)
        self.assertEqual(_xhs_metric_count("2.5亿"),250000000)
        self.assertEqual(_xhs_metric_count("3.4w"),34000)
        self.assertEqual(_xhs_metric_count("暂无"),None)
        self.assertEqual(_xhs_metric_count(None),None)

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

    def test_does_not_open_creator_center_without_creator_login(self):
        async def fail(*args,**kwargs):
            raise AssertionError("must not open Creator Center")
        items=[{"item_id":"n1","play_count":0}]
        result=asyncio.run(enrich_xhs_work_metrics(items,fail,object(),object(),creator_login=False))
        self.assertEqual(result,items)

if __name__=="__main__":
    unittest.main()
