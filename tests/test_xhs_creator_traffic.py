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

    async def run_read(self, *replies, own_ids=(OWN,), redirected=None, creator_login=False):
        async def goto(url, **kwargs):
            self.page.url = redirected or url
            for r in replies:
                self.page.enqueue(r)

        async def evaluate(js, value):
            if isinstance(value, list):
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

    async def test_public_170_without_native_list_uses_one_confirmed_id_and_rotates(self):
        ids = tuple(f"{i:024x}" for i in range(170))
        self.result["body"] = json.dumps(detail(ids[0], play_count=0, view_count=4, impl_count=29))
        rows, err, used = await self.run_read(own_ids=ids)
        self.assertEqual((len(rows), err, used), (170, "", True))
        self.assertEqual(self.requested, [DETAIL+ids[0]])
        self.assertEqual(list(self.observed), [ids[0]])
        self.assertEqual(self.observed[ids[0]][1], {"plays":0,"reads":4,"impressions":29})
        self.assertEqual(self.diagnostic["list_status"], "absent")
        self.assertEqual(self.diagnostic["detail_status"], "explicit_counts")
        self.assertEqual(self.diagnostic["reason"], "play_observed")
        self.observed, self.diagnostic = {}, {}
        await self.run_read(own_ids=ids)
        self.assertEqual(self.requested, [DETAIL+ids[0], DETAIL+ids[1]])
        self.assertEqual(self.diagnostic["detail_status"], "id_mismatch")
        self.assertFalse(self.observed)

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
        await self.run_read()
        self.assertEqual(self.observed[OWN][1], {"reads":4, "impressions":29})
        self.assertEqual(self.diagnostic["reason"], "read_observed")

    async def test_wrong_detail_id_invalid_and_auth_never_produce_observations(self):
        for status, body, verdict in (
                (403, "", "guarded"), (429, "", "guarded"), (500, "", "http_error"),
                (200, "secret", "unparsed"), (200, json.dumps(detail(OTHER, playCount=91)), "id_mismatch")):
            with self.subTest(status=status):
                self.requested, self.diagnostic = [], {}
                self.result = {"status":status,"body":body}
                await self.run_read()
                self.assertEqual(self.requested,[DETAIL+OWN])
                self.assertEqual(self.diagnostic["detail_status"], verdict)
                self.assertFalse(self.observed)
                self.assertNotIn("secret",str(self.diagnostic))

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
