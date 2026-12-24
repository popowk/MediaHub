"""Isolated creator-center fixtures. They never navigate to a live account."""
from __future__ import annotations

from collections import OrderedDict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mediahub import xhs_stats_patch as stats, upstream
from mediahub.account_sync import xhs_traffic_detail
from mediahub.diagnostics import task_detail
from mediahub.logs import log_issue_summary
from mediahub.xhs_creator_traffic import read_manager_traffic

HOST = "https://creator.xiaohongshu.com"
LIST = HOST + "/api/galaxy/creator/note/user/posted?private=secret"
V2 = HOST + "/api/galaxy/v2/creator/note/user/posted?tab=0&page=0"
DETAIL = HOST + "/api/galaxy/creator/datacenter/note/base?note_id="
OWN, OTHER = "a" * 24, "b" * 24


def response(data, url=LIST, status=200):
    return Mock(url=url, status=status, json=AsyncMock(return_value=data))


def detail(ident, **counts):
    return {"success": True, "code": 0,
            "data": {"noteInfo": {"id": ident, "type": "video"}, **counts}}


class Inbox:
    def __init__(self, page, capture):
        page.enqueue = lambda r: capture(r) and self.queue.append(r)
        self.queue = []

    async def wait(self, ms, handler, ready):
        while self.queue:
            await handler(self.queue.pop(0))
            if ready():
                break


class CreatorReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(upstream, "DEFAULT_STORE", Path(tmp.name)/"local.sqlite"))
        self.enterContext(patch.object(stats, "_DETAIL_ATTEMPTS", OrderedDict()))
        self.visible, self.requested, self.observed, self.diagnostic = [], [], {}, {}
        self.auth = AsyncMock(return_value="")
        self.result = {"status": 200, "body": json.dumps(detail(OWN, videoPlayCount=9, view_count=4, impl_count=29))}
        self.page = Mock()
        self.page.get_by_role.return_value.first.is_visible = AsyncMock(return_value=False)

    async def run_read(self, *replies, own_ids=(OWN,), redirected=None, creator_login=False, late_response=None):
        async def goto(url, **kwargs):
            self.page.url = redirected or url
            for r in replies:
                self.page.enqueue(r)

        async def evaluate(js, value):
            if isinstance(value, list):
                if late_response is not None:
                    self.page.enqueue(late_response)
                return self.visible
            self.requested.append(value)
            return self.result

        self.page.goto = AsyncMock(side_effect=goto)
        self.page.evaluate = AsyncMock(side_effect=evaluate)
        public = AsyncMock(return_value=([{"item_id": i} for i in own_ids], ""))
        async def fetch(browser, identity, *, traffic=None, own_note_ids=(), **kwargs):
            return await read_manager_traffic(self.page, 5, own_note_ids, traffic, self.auth, Inbox)

        out = await stats.read_xhs_own_works(public, fetch, object(), object(),
                    creator_login=creator_login, observations=self.observed, diagnostics=self.diagnostic,
                    blocked=lambda err: bool(err))
        self.page.goto.assert_awaited_once()
        self.assertEqual(self.page.goto.call_args.args[0], HOST+"/new/note-manager")
        return out

    async def test_v2_no_pager_continues_verified_pages_until_174(self):
        ids=tuple(f"{n:024x}" for n in range(174))
        def batch(page):
            notes=[{"note_id":i,"view_count":1} for i in ids[7*page:7*page+7]]
            return response({"code":0,"data":{"notes":notes,"page":page+1}},V2[:-1]+str(page))
        self.page.wait_for_timeout=AsyncMock()
        async def evaluate(js,value):
            if isinstance(value,list):
                return []
            self.requested.append(value)
            self.page.enqueue(batch(value))
            return 200
        async def goto(url,**kwargs):
            self.page.url=url
            self.page.enqueue(batch(0))
        self.page.goto=AsyncMock(side_effect=goto)
        self.page.evaluate=AsyncMock(side_effect=evaluate)
        rows,err=await read_manager_traffic(self.page,5,ids,self.diagnostic,self.auth,Inbox)
        self.assertEqual((len(rows),err,self.diagnostic["matched_notes"],self.diagnostic["pages"]),(174,"",174,25))
        self.assertEqual(self.requested,list(range(1,25)))

    async def test_manager_stops_after_rejected_page_without_inventing_a_total(self):
        ids=(OWN,OTHER)
        async def goto(url,**kwargs):
            self.page.url=url
            self.page.enqueue(response({"data":{"notes":[{"note_id":OWN,"view_count":54}]}},V2))
        async def evaluate(js,value):
            if isinstance(value,list):
                return []
            self.requested.append(value)
            self.page.enqueue(response({},V2[:-1]+"1",406))
            return 406
        self.page.goto=AsyncMock(side_effect=goto)
        self.page.wait_for_timeout=AsyncMock()
        self.page.evaluate=AsyncMock(side_effect=evaluate)
        rows,err=await read_manager_traffic(self.page,5,ids,self.diagnostic,self.auth,Inbox)
        self.assertEqual((len(rows),err,self.requested,self.diagnostic["page_http"]),(1,"",[1],406))
        self.assertEqual((self.diagnostic["matched_notes"],self.diagnostic["expected_notes"]),(1,2))

    def test_advance_only_unfiltered_v2_without_exhaustion(self):
        from mediahub.xhs_creator_traffic import _next_list_page
        self.assertEqual(_next_list_page(V2,{}),1)
        self.assertEqual(_next_list_page(V2,{"nextPage":14}),14)
        for url in (LIST,V2+"&token=private",V2+"&page=42",V2.replace("tab=0","tab=3")):
            self.assertIsNone(_next_list_page(url,{}))
        for body in ({"page":-1},{"hasMore":False},{"has_more":0},{"nextPage":"opaque"}):
            self.assertIsNone(_next_list_page(V2,body))

    async def test_v2_manager_174_works_across_pages_to_catalog(self):
        import sqlite3
        from contextlib import closing
        from mediahub.metrics import Store
        from mediahub.work_labels import WorkLabels
        ids=tuple(f"{n:024x}" for n in range(174))
        def batch(start):
            notes=[{"id":"wrapper","note_info":{"note_id":ident,"title":"same","type":"video"},
                    "note_stats":{"video_play_count":i,"view_count":i+50,"impl_count":i+60}}
                   for i,ident in enumerate(ids[start:start+7],start)]
            notes.append({"note_id":OTHER,"title":"same","play_count":99999})
            return response({"success":True,"code":0,"data":{"note_infos":notes,
                             "tags":[{"id":"special.note_time_desc","notes_count":999}]}},
                            V2[:-1]+str(start//7))
        pages=iter(range(7,len(ids),7))
        button=self.page.get_by_role.return_value.first
        button.is_visible=AsyncMock(return_value=True)
        button.is_enabled=AsyncMock(side_effect=[True]*24+[False])
        button.get_attribute=AsyncMock(return_value=None)
        button.click=AsyncMock(side_effect=lambda **kw:self.page.enqueue(batch(next(pages))))
        rows,err,used=await self.run_read(batch(0),own_ids=ids)
        self.assertEqual((len(rows),err,used,button.click.await_count),(174,"",True,24))
        self.assertEqual(self.requested,[])
        self.assertEqual(set(self.observed),set(ids))
        self.assertEqual(self.observed[ids[0]][1],{"plays":0,"reads":50,"impressions":60})
        self.assertEqual(self.diagnostic["matched_notes"],174)
        self.assertEqual(self.diagnostic["list_version"],"v2")
        self.assertIn("新版笔记列表",xhs_traffic_detail(self.diagnostic))
        self.assertEqual(stats.save_xhs_observations(5,self.observed)["saved_notes"],174)
        labels=WorkLabels(Store(upstream.DEFAULT_STORE))
        source=upstream.DEFAULT_STORE.parent/"works.sqlite"
        with closing(sqlite3.connect(source)) as db,db:
            db.execute("""CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform,account_id,item_id,
                         desc,media_type,create_time,fetched_at,status,play_count,like_count,comment_count,
                         share_count,collect_count)""")
            db.executemany("INSERT INTO accountwork(platform,account_id,item_id,media_type,play_count) VALUES('xhs',5,?,'video',?)",
                           [(r["item_id"],r["play_count"]) for r in rows])
        result=labels.list_works(source,platform="xhs",sort="plays")
        self.assertEqual((result[0]["observed_plays"],result[0]["observed_reads"]),(173,223))
        self.assertEqual(labels.list_works(source,platform="xhs",sort="plays",offset=100)[-1]["observed_plays"],0)

    async def test_v2_hex_case_retains_exact_owner_and_rejects_conflict(self):
        await self.run_read(response({"data":{"noteList":[
            {"noteId":OWN.upper(),"note_info":{"id":OWN},"readCount":33},
            {"noteId":OWN.upper(),"note_info":{"id":OTHER},"readCount":90},
            {"noteId":OTHER,"readCount":200}]}},V2))
        self.assertEqual(self.observed[OWN][1],{"reads":33})
        self.assertNotIn(OTHER,self.observed)
        self.assertFalse(self.requested)

    async def test_v2_no_conflicting_ids_and_no_other_hosts(self):
        for url in (V2.replace(HOST,HOST+".invalid"),V2.replace("posted","preview"),
                    V2.replace("https:","http:"),V2.replace("v2/","v3/")):
            self.assertFalse(stats.is_creator_note_response(url))
        await self.run_read(response({"data":{"noteList":[
            {"noteId":OWN,"note_info":{"id":OTHER},"playCount":1000},
            {"stat":{"id":OWN,"playCount":111}},
            {"noteId":OWN,"video":{"id":OTHER,"play_count":"1.2万"}}]}},V2))
        self.assertEqual(self.observed[OWN][1],{"plays":12000})
        self.assertFalse(self.requested)
        logger=Mock()
        task_detail(logger,"work_sync","finished",platform="xhs",traffic_list_version="v2")
        self.assertEqual(json.loads(logger.info.call_args.args[1])["traffic_list_version"],"v2")

    async def test_v2_verification_stops_before_read_or_pagination(self):
        await self.run_read(response({"data":{"notes":[{"id":OWN,"playCount":10}]}},V2,461))
        self.assertEqual(self.diagnostic["list_status"],"guarded")
        self.assertFalse(self.observed or self.requested)

    async def test_v2_video_only_views_with_unavailable_detail_keeps_watch_count(self):
        self.result={"status":406}
        await self.run_read(response({"data":{"notes":[{"id":OWN,"type":"video","view_count":81,
                                                        "impl_count":399}]}},V2))
        self.assertEqual(self.observed[OWN][1],{"reads":81,"impressions":399})
        self.assertEqual(self.requested,[])
        self.assertIn("未单独返回播放量",xhs_traffic_detail(self.diagnostic))

    async def test_native_list_uses_one_confirmed_id_and_rotates(self):
        ids = tuple(f"{i:024x}" for i in range(170))
        self.result["body"] = json.dumps(detail(ids[0], play_count=0, view_count=4, impl_count=29))
        listing=response({'data':{'notes':[{'noteId':i} for i in ids]}})
        rows, err, used = await self.run_read(listing,own_ids=ids)
        self.assertEqual((len(rows), err, used), (170, "", True))
        self.assertEqual(self.requested, [DETAIL+ids[0]])
        self.assertEqual(list(self.observed), [ids[0]])
        self.assertEqual(self.observed[ids[0]][1], {"plays":0,"reads":4,"impressions":29})
        self.assertEqual(self.diagnostic["list_status"], "matched")
        self.assertEqual(self.diagnostic["detail_status"], "explicit_counts")
        self.assertEqual(self.diagnostic["reason"], "play_observed")
        self.observed, self.diagnostic = {}, {}
        await self.run_read(listing,own_ids=ids)
        self.assertEqual(self.requested, [DETAIL+ids[0], DETAIL+ids[1]])
        self.assertEqual(self.diagnostic["detail_status"], "id_mismatch")
        self.assertFalse(self.observed)

    async def test_171_public_ids_without_creator_list_never_probe_for_missing_detail(self):
        ids=tuple(f"{i:024x}" for i in range(171))
        self.result={"status":406}  # old fallback would have produced this
        rows,err,used=await self.run_read(own_ids=ids)
        self.assertEqual((len(rows),err,used),(171,"",False))
        self.assertEqual(self.requested,[])
        self.assertEqual(self.observed,{})
        self.assertFalse(any("play_count" in row for row in rows))
        self.assertEqual((self.diagnostic["list_status"],self.diagnostic["visible_ids"]),("absent",0))

    async def test_native_detail_arriving_during_dom_read_is_not_lost_without_a_list(self):
        late=response(detail(OWN,videoPlayCount=7,view_count=12),DETAIL+OWN)
        rows,err,used=await self.run_read(late_response=late)
        self.assertEqual((self.requested,err,used),([],"",True))
        self.assertEqual((self.diagnostic["matched_notes"],self.diagnostic["list_status"]),(0,"absent"))
        self.assertEqual((rows[0]["play_count"],self.observed[OWN][1]),(7,{"plays":7,"reads":12}))

    async def test_passive_406_does_not_request_again_or_discard_verified_visible_zero(self):
        self.visible=[{"noteId":OWN,"playCount":0}]
        rows,err,used=await self.run_read(response({},DETAIL+OWN,status=406))
        self.assertEqual((self.requested,err,used),([],"",True))
        self.assertEqual((self.diagnostic["detail_http"],self.diagnostic["detail_status"]),(406,"http_error"))
        self.assertEqual((rows[0]["play_count"],self.observed[OWN][1]),(0,{"plays":0}))

    async def test_visible_and_passive_counts_do_not_require_list_or_foreign_probe(self):
        self.visible = [{"noteId":OWN,"playCount":5},{"noteId":OTHER,"playCount":600}]
        await self.run_read(response(detail(OTHER, videoPlayCount=300), DETAIL+OTHER),
                            response(detail(OWN, view_count=42, impl_count=900), DETAIL+OWN))
        self.assertEqual(self.requested, [])
        self.assertEqual(list(self.observed), [OWN])
        self.assertEqual(self.observed[OWN][1], {"reads":42, "impressions":900, "plays":5})
        self.assertEqual(self.diagnostic["visible_notes"], 1)

    async def test_explicit_empty_unparsed_mismatch_and_http_are_not_missing(self):
        for reply, status in (
                (response({"data":{"notes":[]}}), "empty"),
                (response({"data":{"unexpected":[{"id":OWN,"playCount":42}]}}), "unparsed"),
                (response({"data":{"notes":[{"bogus":"secret"}]}}), "unparsed"),
                (response({"code":1,"data":{"notes":[{"id":OWN,"playCount":42}]}}), "unparsed"),
                (response({"data":{"notes":[{"id":OTHER,"playCount":42}]}}), "id_mismatch"),
                (response({},status=502), "http_error"),
                (response({},status=429), "guarded")):
            with self.subTest(status=status):
                self.diagnostic = {}
                await self.run_read(reply)
                self.assertEqual(self.diagnostic["list_status"], status)
                self.assertEqual(self.diagnostic["list_http"], reply.status)
                self.assertEqual(self.requested, [])
                self.assertFalse(self.observed)
                self.assertNotIn("secret", str(self.diagnostic))

    async def test_no_unverified_origin_or_login_probes(self):
        for url in (HOST+".invalid/new/note-manager", HOST+"/new/note-manager-other", HOST+"/publish/publish"):
            await self.run_read(redirected=url)
            self.assertEqual(self.diagnostic["list_status"], "wrong_page")
            self.page.evaluate.assert_not_awaited()
        self.auth.return_value = "verification_required"
        await self.run_read()
        self.page.evaluate.assert_not_awaited()
        self.assertEqual(self.requested, [])

    async def test_matching_native_zero_is_not_overwritten_by_dom(self):
        self.visible = [{"noteId":OWN,"playCount":9,"viewCount":43}]
        await self.run_read(response({"success":True,"data":{"notes":[None,{"id":OWN,"videoPlayCount":0},
                                                               {"id":OTHER,"videoPlayCount":999}]}}))
        self.assertEqual(self.requested, [])
        self.assertEqual(self.observed[OWN][1], {"plays":0, "reads":43})
        self.assertEqual(self.diagnostic["matched_notes"], 1)

    async def test_saved_creator_login_keeps_creator_first_and_works_without_public_ids(self):
        rows, err, used = await self.run_read(response({"data":{"notes":[{"id":OTHER,"playCount":15}]}}),
                                              creator_login=True)
        self.assertEqual((err,used), ("",True))
        self.assertEqual(rows[0]["item_id"], OTHER)
        self.assertEqual(self.observed[OTHER][1], {"plays":15})
        self.assertEqual(self.requested, [])

    async def test_verified_detail_read_or_exposure_is_not_playback(self):
        self.result["body"] = json.dumps(detail(OWN, view_count=4, impl_count=29))
        await self.run_read(response({"data":{"notes":[{"id":OWN}]}}))
        self.assertEqual(self.observed[OWN][1], {"reads":4, "impressions":29})
        self.assertEqual(self.diagnostic["reason"], "read_observed")

    async def test_wrong_detail_id_invalid_and_auth_never_produce_observations(self):
        for status, body, verdict in (
                (403, "", "guarded"), (429, "", "guarded"), (500, "", "http_error"),
                (200, "secret", "unparsed"), (200, json.dumps(detail(OTHER, playCount=91)), "id_mismatch")):
            with self.subTest(status=status):
                self.requested, self.diagnostic = [], {}
                self.result = {"status":status,"body":body}
                await self.run_read(response({"data":{"notes":[{"id":OWN}]}}))
                self.assertEqual(self.requested,[DETAIL+OWN])
                self.assertEqual(self.diagnostic["detail_status"], verdict)
                self.assertFalse(self.observed)
                self.assertNotIn("secret",str(self.diagnostic))

    def test_export_summary_distinguishes_406_from_no_visible_id_and_no_labelled_value(self):
        from mediahub.xhs_traffic_status import traffic_issue
        previous={"traffic_reason":"creator_no_notes","traffic_detail_status":"http_error","traffic_detail_http":406}
        self.assertIn("406",traffic_issue(previous))
        for count,phrase in ((0,"页面未匹配本人作品"),(3,"没有可确认流量指标")):
            logger=Mock()
            task_detail(logger,"work_sync","finished",platform="xhs",traffic_list_status="absent",
                        traffic_reason="creator_no_notes",traffic_visible_ids=count,raw_url="redacted.invalid")
            fmt,value=logger.info.call_args.args
            self.assertNotIn("redacted",value)
            self.assertEqual(json.loads(value)["traffic_visible_ids"],count)
            self.assertIn(phrase,traffic_issue(json.loads(value)))

    def test_allowlisted_diagnostics_and_summary_keep_legacy_but_not_recovered_issues(self):
        lines = []
        for i, state in enumerate(("absent","empty","id_mismatch","unparsed","secret","matched","absent")):
            logger = Mock()
            task_detail(logger,"work_sync","finished",platform="xhs", traffic_list_status=state,
                        traffic_reason="play_observed" if i==6 else "creator_no_notes",
                        traffic_list_http=201, traffic_detail_status="secret", traffic_detail_http=880,
                        traffic_visible_notes=1, traffic_matched_notes=-1, raw="secret")
            fmt,value = logger.info.call_args.args
            self.assertNotIn("secret", value)
            self.assertNotIn("traffic_detail_http", value)
            self.assertNotIn("traffic_matched_notes", value)
            self.assertEqual(json.loads(value)["traffic_visible_notes"],1)
            lines.append(f"2026-12-17 16:53:5{i},000 INFO "+fmt%value)
        grouped = log_issue_summary(lines)
        self.assertEqual(grouped["issue_groups"],5)
        self.assertEqual(sum(row["count"] for row in grouped["issues"]), 6)
        self.assertNotIn("secret",str(grouped))
        self.assertEqual(xhs_traffic_detail({"list_status":"secret","detail_status":["secret"]}),"")
