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

    def test_creator_only_nested_note_recovery_and_missing_fields(self):
        from mediahub.xhs_stats_patch import creator_note_rows
        data={"result":{"notes":[{"noteInfo":{"noteId":"n1","title":"笔记","stats":{"viewCount":"2万","impressionCount":90000}}}]}}
        notes=list(creator_note_rows(data))[0]
        async def fetcher(*args,**kwargs):
            return notes,""
        seen={}
        result=asyncio.run(enrich_xhs_work_metrics([],fetcher,object(),object(),creator_login=True,observations=seen,allow_creator_only=True))
        self.assertEqual(result,[{"item_id":"n1","desc":"笔记","play_count":20000}])
        self.assertEqual(seen["n1"][1],{"reads":20000,"impressions":90000})
        self.assertEqual(asyncio.run(enrich_xhs_work_metrics([],fetcher,object(),object(),creator_login=False,allow_creator_only=True)),[])

    def test_profile_count_fallback_requires_same_identity(self):
        from mediahub.xhs_stats_patch import merge_creator_profile_counts
        public={"user_id":"u","nickname":"账号"}
        creator={"user_id":"u","follower_count":"1.2万"}
        self.assertEqual(merge_creator_profile_counts(public,creator)["follower_count"],12000)
        self.assertEqual(merge_creator_profile_counts(public,{**creator,"user_id":"other"}),public)

    def test_creator_profile_nested_identity_fills_only_missing_counts(self):
        from mediahub.xhs_stats_patch import merge_creator_profile_counts
        public={"basic_info":{"userId":"u"},"statistics":{"noteCount":9}}
        creator={"userInfo":{"user_id":"u"},"statistics":{"fansCount":{"count":"123"},"noteCount":42}}
        merged=merge_creator_profile_counts(public,creator)
        self.assertEqual(merged["follower_count"],123)
        self.assertNotIn("note_count",merged)
        conflict={**creator,"userId":"other"}
        self.assertEqual(merge_creator_profile_counts(public,conflict),public)
        self.assertEqual(merge_creator_profile_counts({"nickname":"same"},creator),{"nickname":"same"})
        self.assertEqual(merge_creator_profile_counts({**public,"fansCount":7},creator)["fansCount"],7)

    def test_native_profile_counts_require_verified_identity_and_ignore_likes(self):
        from mediahub.xhs_stats_patch import own_profile_metrics, flatten_creator_profile
        author={"user_id":"u","basic_info":{"nickname":"账号"},
                "interactions":[{"type":"fans","count":"1.2万"},{"type":"liked","count":99999}],
                "statistics":{"noteCount":"38"}}
        self.assertEqual(own_profile_metrics(author,"u"),{"follower_count":12000,"aweme_count":38})
        self.assertEqual(own_profile_metrics(author,"other"),{})
        self.assertEqual(own_profile_metrics({**author,"basic_info":{"userId":"other"}},"u"),{})
        profile=flatten_creator_profile({"userInfo":{"userId":"u","userName":"账号","fansCount":{"count":"123"}}})
        self.assertEqual((profile["userId"],profile["follower_count"]),("u",123))

    def test_creator_collection_extends_partial_public_list(self):
        async def fetcher(*args,**kwargs):
            return [{"noteId":"first","viewCount":20},{"noteId":"second","readCount":30,"impression":40}],""
        seen={}
        items=[{"item_id":"first","play_count":0}]
        result=asyncio.run(enrich_xhs_work_metrics(items,fetcher,object(),object(),creator_login=True,allow_creator_only=True,observations=seen))
        self.assertEqual({w["item_id"]:w["play_count"] for w in result},{"first":20,"second":30})
        self.assertEqual(seen["second"][1],{"reads":30,"impressions":40})

    def test_native_pagination_stops_when_no_new_rows(self):
        from mediahub.xhs_stats_patch import collect_creator_pages
        from unittest.mock import AsyncMock, Mock
        collected={"first":{}}
        button=Mock()
        button.is_visible=AsyncMock(return_value=True)
        button.is_enabled=AsyncMock(return_value=True)
        button.get_attribute=AsyncMock(return_value=None)
        button.click=AsyncMock()
        page=Mock()
        page.get_by_role.return_value.first=button
        responses=Mock()
        async def wait(*args,**kwargs):
            collected["second"]={}
        responses.wait=AsyncMock(side_effect=wait)
        asyncio.run(collect_creator_pages(page,responses,None,collected,max_pages=10))
        self.assertEqual(button.click.await_count,2)
        self.assertEqual(set(collected),{"first","second"})

    def test_creator_note_endpoint_and_read_field_variants(self):
        from mediahub.xhs_stats_patch import is_creator_note_response, creator_note_rows, note_metrics
        self.assertTrue(is_creator_note_response("https://creator.xiaohongshu.com/api/galaxy/creator/note/user/list?page=2"))
        self.assertFalse(is_creator_note_response("https://creator.xiaohongshu.com.example.org/api/galaxy/creator/note/user/list"))
        self.assertFalse(is_creator_note_response("https://creator.xiaohongshu.com/api/galaxy/user/info"))
        rows=[{"noteId":"n","statInfo":{"readNum":"2万","exposureNum":90000}}]
        self.assertEqual(list(creator_note_rows(rows)),[rows])
        self.assertEqual(note_metrics(rows[0]),{"reads":20000,"impressions":90000})

    def test_traffic_diagnostics_distinguish_exposure_and_no_authorization(self):
        async def fetcher(*args,**kwargs):
            return [{"noteId":"n","impression":999}],""
        info={}
        rows=asyncio.run(enrich_xhs_work_metrics([{"item_id":"n","play_count":0}],fetcher,object(),object(),creator_login=True,diagnostics=info))
        self.assertEqual(rows[0]["play_count"],0)
        self.assertEqual(info,{"notes":1,"reads":0,"impressions":1,"reason":"exposure_only"})
        info={}
        asyncio.run(enrich_xhs_work_metrics([],fetcher,object(),object(),creator_login=False,diagnostics=info))
        self.assertEqual(info["reason"],"creator_not_authorized")

    def test_kuaishou_flat_and_nested_profile_feed_normalization(self):
        from mediahub.xhs_stats_patch import normalize_ks_feed
        nested=normalize_ks_feed({"photo":{"photoId":"p1","viewCount":20}})
        self.assertEqual(nested["photo"]["id"],"p1")
        flat=normalize_ks_feed({"photo_id":"p2","caption":"作品","createTime":1800000000000,"playCount":123})
        self.assertEqual(flat["photo"]["id"],"p2")
        self.assertEqual(flat["photo"]["timestamp"],1800000000000)
        self.assertEqual(flat["photo"]["playCount"],123)
        self.assertEqual(normalize_ks_feed({"id":"user1","name":"账号"}),{})
        self.assertEqual(normalize_ks_feed(None),{})

if __name__=="__main__":
    unittest.main()

class XhsExplicitPlaybackTest(unittest.TestCase):
    def test_plays_reads_and_impressions_remain_separate(self):
        self.assertEqual(note_metrics({"playCount":123,"readCount":456,"impressionCount":789}),
                         {"plays":123,"reads":456,"impressions":789})
        self.assertEqual(note_metrics({"video_play_count":0}),{"plays":0})
        self.assertEqual(note_metrics({"video_stats":{"play_cnt":82},"view_count":95}),{"plays":82,"reads":95})
        self.assertEqual(note_metrics({"videoPlayCnt":0,"view_count":48}),{"plays":0,"reads":48})
        self.assertEqual(note_metrics({"viewCount":50}),{"reads":50})
        self.assertEqual(note_metrics({"exposureNum":99}),{"impressions":99})
        async def fetcher(*args,**kwargs):
            return [{"noteId":"video","playCount":123,"readCount":456}],""
        seen={}
        rows=asyncio.run(enrich_xhs_work_metrics([{"item_id":"video"}],fetcher,object(),object(),creator_login=True,observations=seen))
        self.assertEqual(rows[0]["play_count"],123)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"metrics.sqlite"
            save_xhs_observations(1,seen,path)
            with closing(Store(path).connect()) as db:
                self.assertEqual(dict(db.execute("SELECT metric,value FROM observation")),{"plays":123,"reads":456})

class DirectCreatorReadTests(unittest.TestCase):
    def test_authorized_creator_first_without_public_profile(self):
        from mediahub.xhs_stats_patch import read_xhs_own_works
        from unittest.mock import AsyncMock
        public=AsyncMock(side_effect=AssertionError("no redundant public read"))
        creator=AsyncMock(return_value=([{"noteId":"n","readCount":123}], ""))
        seen,diagnostic={},{}
        rows,error,used=asyncio.run(read_xhs_own_works(public,creator,object(),object(),
            creator_login=True,observations=seen,diagnostics=diagnostic))
        self.assertEqual((error,used),("",True))
        self.assertEqual(rows[0]["play_count"],123)
        self.assertEqual(seen["n"][1],{"reads":123})
        self.assertEqual(diagnostic["source"],"creator_first")
        creator.assert_awaited_once()
        public.assert_not_awaited()

    def test_live_profile_without_saved_creator_state_matches_only_own_ids(self):
        from mediahub.xhs_stats_patch import read_xhs_own_works
        from unittest.mock import AsyncMock
        public=AsyncMock(return_value=([{"item_id":"own","play_count":0}],""))
        creator=AsyncMock(return_value=([{"noteId":"own","viewCount":45},
                                        {"noteId":"other","playCount":999}],""))
        seen={}
        rows,error,used=asyncio.run(read_xhs_own_works(public,creator,object(),object(),
            creator_login=False,observations=seen))
        self.assertEqual([r["item_id"] for r in rows],["own"])
        self.assertEqual(seen["own"][1],{"reads":45})
        self.assertNotIn("other",seen)
        self.assertEqual((error,used),("",True))

    def test_creator_auth_failure_does_not_trigger_public_read(self):
        from mediahub.xhs_stats_patch import read_xhs_own_works
        from unittest.mock import AsyncMock
        public=AsyncMock()
        creator=AsyncMock(return_value=([],"verification_required"))
        rows,error,used=asyncio.run(read_xhs_own_works(public,creator,object(),object(),
            creator_login=True,blocked=lambda e:e=="verification_required"))
        self.assertEqual((rows,error,used),([],"verification_required",False))
        public.assert_not_awaited()

    def test_duplicate_native_rows_and_visible_fallback_keep_explicit_values(self):
        from mediahub.xhs_stats_patch import merge_creator_note,read_visible_creator_metrics
        from unittest.mock import AsyncMock,Mock
        row=merge_creator_note({"noteId":"n","readCount":0},{"noteId":"n","title":"test"})
        self.assertEqual(note_metrics(row),{"reads":0})
        page=Mock(url="https://creator.xiaohongshu.com/new/note-manager")
        page.evaluate=AsyncMock(return_value=[{"noteId":"n","readCount":99,"playCount":23},
                                              {"noteId":"unrelated","playCount":88}])
        collected={"n":row}
        asyncio.run(read_visible_creator_metrics(page,collected))
        self.assertEqual(note_metrics(collected["n"]),{"reads":0,"plays":23})
        self.assertNotIn("unrelated",collected)
        page.url="https://example.org/new/note-manager"
        asyncio.run(read_visible_creator_metrics(page,collected))
        self.assertEqual(page.evaluate.await_count,1)

    def test_new_native_value_replaces_previous_canonical_value(self):
        from mediahub.xhs_stats_patch import merge_creator_note
        note=merge_creator_note({"noteId":"n","readCount":12},{"noteId":"n","stat":{"readCount":30}})
        self.assertEqual(note_metrics(note),{"reads":30})
        self.assertEqual(note_metrics(merge_creator_note(note,{"noteId":"n","readCount":0})),{"reads":0})


class CreatorDataCenterSampleTests(unittest.TestCase):
    def setUp(self):
        self.ident="a"*24
        self.url="https://creator.xiaohongshu.com/api/galaxy/creator/datacenter/note/base?note_id="+self.ident
        self.sample={"success":True,"code":0,"data":{"noteInfo":{
            "id":self.ident,"title":"样例视频","postTime":1797159627000,
            "type":"video","xsec_token":"redacted-fixture","coverUrl":"https://example.invalid"},
            "viewData":[],"fansData":[]}}

    def test_sample_without_fake_counts(self):
        from mediahub.xhs_stats_patch import creator_detail_note,creator_work,note_metrics
        row=creator_detail_note(self.url,self.sample,self.ident)
        self.assertEqual(creator_work(row)["create_time"],1797159627)
        self.assertEqual(creator_work(row)["media_type"],"video")
        self.assertEqual(note_metrics(row),{})
        self.assertEqual(row["_mediahub_detail_status"],"empty_series")
        self.assertNotIn("redacted-fixture",str(row))
        latest="https://creator.xiaohongshu.com/api/galaxy/creator/home/latest_note_data"
        self.assertEqual(creator_detail_note(latest,self.sample)["id"],self.ident)
        self.assertIsNone(creator_detail_note(self.url.replace(self.ident,"0"*24),self.sample))
        self.assertIsNone(creator_detail_note(self.url.replace("creator.xiaohongshu.com","example.invalid"),self.sample))

    def test_unknown_series_not_summed(self):
        from mediahub.xhs_stats_patch import creator_detail_note,note_metrics
        self.sample["data"]["viewData"]=[{"date":"2026-12-14","playCount":12}]
        self.sample["data"]["fansData"]=[{"value":123}]
        row=creator_detail_note(self.url,self.sample)
        self.assertEqual(note_metrics(row),{})
        self.assertEqual(row["_mediahub_detail_status"],"unmapped_series")

    def test_one_probe_preserves_known_count_and_respects_origin(self):
        import json
        from mediahub.xhs_stats_patch import probe_creator_note_detail,note_metrics
        from unittest.mock import AsyncMock,Mock
        page=Mock(url="https://creator.xiaohongshu.com/new/note-manager")
        page.evaluate=AsyncMock(return_value={"status":200,"body":json.dumps(self.sample)})
        rows={self.ident:{"noteId":self.ident,"impressionCount":50},"b"*24:{"noteId":"b"*24}}
        self.assertEqual(asyncio.run(probe_creator_note_detail(page,rows)),"")
        page.evaluate.assert_awaited_once()
        self.assertEqual(page.evaluate.call_args.args[1],self.url)
        self.assertEqual(note_metrics(rows[self.ident]),{"impressions":50})
        self.assertEqual(rows[self.ident]["_mediahub_detail_status"],"empty_series")
        page.evaluate.reset_mock()
        page.url="https://example.invalid/new/note-manager"
        asyncio.run(probe_creator_note_detail(page,rows))
        page.evaluate.assert_not_awaited()


class CreatorActualSnakeCaseTests(unittest.TestCase):
    def test_saved_subtotal_matches_175_distinct_notes_in_platform_report(self):
        from mediahub.account_sync import xhs_traffic_detail
        from mediahub.report import build_report
        from datetime import timedelta
        now=datetime.now(timezone.utc)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"metrics.sqlite"
            save_xhs_observations(5,{f"{1:024x}":(now-timedelta(hours=1),{"reads":54})},path)
            seen={f"{i:024x}":(now,{"reads":i}) for i in range(175)}
            saved=save_xhs_observations(5,seen,path)
            self.assertIn("175 篇笔记阅读小计 15,225 次",xhs_traffic_detail(saved))
            self.assertNotIn("小计",xhs_traffic_detail(dict(saved,saved_read_total=True)))
            result=build_report(Store(path),now-timedelta(days=1),now+timedelta(seconds=1))
            metrics=result["platforms"][0]["metrics"]
            self.assertEqual(metrics["reads"]["end"],15225)
            self.assertEqual(metrics["reads"]["end_covered"],175)
            self.assertIsNone(metrics["plays"]["end"])

    def test_native_sample_saved_to_real_report(self):
        from mediahub.xhs_stats_patch import creator_detail_note,creator_work
        from mediahub.report import build_report
        from datetime import timedelta
        ident="a"*24
        url="https://creator.xiaohongshu.com/api/galaxy/creator/datacenter/note/base?note_id="+ident
        sample={"code":0,"success":True,"data":{"note_info":{"id":ident,
            "view_count":4,"type":"VIDEO","post_time":1797159627000,"desc":"样例"},
            "view_count":4,"impl_count":29,"like_count":1,"collect_count":1,
            "comment_count":0,"share_count":0,"hour":{"view_list":[{"count":1}]},
            "day":{"imp_list":[{"count":28}]},"result":{"success":True,"code":0}}}
        note=creator_detail_note(url,sample,ident)
        self.assertEqual(note_metrics(note),{"reads":4,"impressions":29})
        self.assertEqual(creator_work(note)["media_type"],"video")
        self.assertEqual(creator_work(note)["create_time"],1797159627)
        async def fetcher(*args,**kwargs):
            return [note],""
        seen={}
        rows=asyncio.run(enrich_xhs_work_metrics([{"item_id":ident}],fetcher,object(),object(),
            creator_login=True,observations=seen))
        self.assertEqual(rows[0]["play_count"],4)
        self.assertEqual(rows[0]["collect_count"],1)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"metrics.sqlite"
            self.assertEqual(save_xhs_observations(5,seen,path),{"saved_notes":1,"save_status":"saved","saved_reads":1,"saved_read_total":4})
            now=datetime.now(timezone.utc)
            result=build_report(Store(path),now-timedelta(days=1),now+timedelta(seconds=1))
            self.assertEqual(result["totals"]["reads"]["end"],4)
            self.assertEqual(result["totals"]["impressions"]["end"],29)
            self.assertIsNone(result["totals"]["plays"]["end"])

    def test_sparse_duplicate_rows_keep_observed_traffic_and_engagement(self):
        from mediahub.xhs_stats_patch import creator_detail_note,creator_work
        ident="a"*24
        url="https://creator.xiaohongshu.com/api/galaxy/creator/datacenter/note/base?note_id="+ident
        detail=creator_detail_note(url,{"success":True,"code":0,"data":{
            "note_info":{"id":ident},"like_count":7,"comment_count":0,
            "viewData":[],"fansData":[]}},ident)
        self.assertEqual(creator_work(detail)["like_count"],7)
        self.assertEqual(creator_work({"noteId":ident,"likes":"暂无",
                                      "stats":{"like_count":9}})["like_count"],9)
        async def fetcher(*args,**kwargs):
            return [{"noteId":ident,"videoPlayCount":12,"viewCount":18},detail,
                    {"noteId":ident,"title":"sparse"}],""
        seen={}
        rows=asyncio.run(enrich_xhs_work_metrics([{"item_id":ident}],fetcher,object(),object(),
            creator_login=True,observations=seen))
        self.assertEqual(seen[ident][1],{"plays":12,"reads":18})
        self.assertEqual(rows[0]["like_count"],7)
        self.assertEqual(rows[0]["comment_count"],0)
        self.assertEqual(rows[0]["play_count"],12)

    def test_next_note_selected_after_prior_observation(self):
        from mediahub.xhs_stats_patch import detail_candidates
        a,b="a"*24,"b"*24
        rows={a:{"id":a},b:{"id":b}}
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"metrics.sqlite"
            store=Store(path)
            store.observe("xhs","5",a,datetime.now(timezone.utc),{"reads":4},"xhs_creator_note_manager")
            self.assertEqual(detail_candidates(rows,5,path),[b,a])
            self.assertEqual(detail_candidates(rows,6,path),[a,b])

    def test_failed_detail_attempt_rotates_without_fabricating_observations(self):
        import json
        from unittest.mock import AsyncMock, Mock, patch
        from collections import OrderedDict
        from mediahub import xhs_stats_patch as stats
        from mediahub import upstream
        a,b,c="a"*24,"b"*24,"c"*24
        rows={ident:{"id":ident} for ident in (a,b,c)}
        page=Mock(url="https://creator.xiaohongshu.com/new/note-manager")
        sample={"success":True,"code":0,"data":{"noteInfo":{"id":b},
            "viewData":[],"fansData":[]}}
        page.evaluate=AsyncMock(side_effect=[{"status":500},
            {"status":200,"body":json.dumps(sample)},{"status":429}])
        with TemporaryDirectory() as tmp, patch.object(upstream,"DEFAULT_STORE",Path(tmp)/"metrics.sqlite"), patch.object(stats,"_DETAIL_ATTEMPTS",OrderedDict()):
            async def exercise():
                self.assertEqual(await stats.probe_creator_note_detail(page,rows,account_id=5),"")
                self.assertEqual(await stats.probe_creator_note_detail(page,rows,account_id=5),"")
                self.assertTrue((await stats.probe_creator_note_detail(page,rows,account_id=5)).startswith("rate_limited:"))
            asyncio.run(exercise())
            self.assertEqual([call.args[1].split("=")[-1] for call in page.evaluate.await_args_list],[a,b,c])
            self.assertEqual(stats.note_metrics(rows[b]),{})
            self.assertEqual(rows[b]["_mediahub_detail_status"],"empty_series")
            self.assertEqual(stats.detail_candidates(rows,6),[a,b,c])
            self.assertEqual(stats.detail_candidates(rows,5),[a,b,c])

    def test_detail_attempt_cache_is_bounded(self):
        from unittest.mock import patch
        from collections import OrderedDict
        from mediahub import xhs_stats_patch as stats
        with patch.object(stats,"_DETAIL_ATTEMPTS",OrderedDict()), patch.object(stats,"_MAX_DETAIL_ATTEMPTS",2):
            for ident in ("a"*24,"b"*24,"c"*24):
                stats.remember_detail_attempt(5,ident)
            self.assertEqual(list(stats._DETAIL_ATTEMPTS),[("5","b"*24),("5","c"*24)])

    def test_detail_attempt_rotation_survives_restart_without_fake_metrics(self):
        from unittest.mock import patch
        from collections import OrderedDict
        from contextlib import closing
        from mediahub import xhs_stats_patch as stats
        a,b,c="a"*24,"b"*24,"c"*24
        rows={ident:{"id":ident} for ident in (a,b,c)}
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"metrics.sqlite"
            with patch.object(stats,"_DETAIL_ATTEMPTS",OrderedDict()):
                stats.remember_detail_attempt(5,a,persist=True,destination=path)
            with patch.object(stats,"_DETAIL_ATTEMPTS",OrderedDict()):
                self.assertEqual(stats.detail_candidates(rows,5,path),[b,c,a])
                self.assertEqual(stats.detail_candidates(rows,6,path),[a,b,c])
                stats.remember_detail_attempt(5,b,persist=True,destination=path)
                self.assertEqual(stats.detail_candidates(rows,5,path),[c,a,b])
            with closing(Store(path).connect()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM observation").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM xhs_detail_attempt").fetchone()[0],2)

    def test_persistent_detail_attempts_are_bounded(self):
        from unittest.mock import patch
        from contextlib import closing
        from mediahub import xhs_stats_patch as stats
        with TemporaryDirectory() as tmp, patch.object(stats,"_MAX_DETAIL_ATTEMPTS",2):
            path=Path(tmp)/"metrics.sqlite"
            for i,ident in enumerate(("a"*24,"b"*24,"c"*24)):
                stats.persist_detail_attempt(5,ident,f"2026-12-14T00:00:0{i}+00:00",path)
            with closing(Store(path).connect()) as db:
                self.assertEqual([row[0] for row in db.execute("SELECT item_id FROM xhs_detail_attempt ORDER BY attempted_at")],["b"*24,"c"*24])

class NativeCreatorDetailCaptureTest(unittest.TestCase):
    def test_native_detail_merges_only_own_note_and_preserves_metrics(self):
        from mediahub.xhs_stats_patch import remember_creator_detail,merge_creator_details
        from mediahub.xhs_stats_patch import note_metrics
        own="a"*24
        other="b"*24
        details={}
        for ident in (own,other):
            url="https://creator.xiaohongshu.com/api/galaxy/creator/datacenter/note/base?note_id="+ident
            remember_creator_detail(details,url,{"success":True,"code":0,"data":{
                "note_info":{"id":ident,"type":"VIDEO"},"view_count":42,"impl_count":120}})
        works={own:{"noteId":own,"play_count":12}}
        merge_creator_details(works,details)
        self.assertEqual(set(works),{own})
        self.assertEqual(note_metrics(works[own]),{"plays":12,"reads":42,"impressions":120})
        self.assertEqual(note_metrics({"noteId":own,"view_count":3,"impl_count":9}),{"reads":3,"impressions":9})

    def test_observation_failure_is_visible_not_a_false_success(self):
        from unittest.mock import patch
        from datetime import datetime,timezone
        from mediahub.xhs_stats_patch import save_xhs_observations
        from mediahub.metrics import Store
        with TemporaryDirectory() as tmp,patch.object(Store,"observe_batch",side_effect=OSError("private path")):
            result=save_xhs_observations(5,{"a"*24:(datetime.now(timezone.utc),{"reads":42})},Path(tmp)/"metrics.sqlite")
            self.assertEqual(result,{"saved_notes":0,"save_status":"failed"})
