"""Explicit platform deletion evidence, with no account or network access."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mediahub.douyin_comment_read import OwnWorkPages, save_deleted_comments


class Native:
    last_error = ""

    async def fetch_comments_page(self, *args):
        return dict(status_code=0, comments=self.roots, has_more=0, total=len(self.roots))

    async def fetch_replies_page(self, *args):
        return dict(status_code=0, comments=self.replies, has_more=0, total=len(self.replies))


class Reader(OwnWorkPages, Native):
    async def _read_pages(self, item_id):
        await self.fetch_comments_page(item_id)
        if self.replies:
            await self.fetch_replies_page(item_id, "20")


class DeletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = Reader()
        self.reader.roots = [dict(aweme_id="10", cid="20", text="评论已删除", status=1)]
        self.reader.replies = []

    async def test_explicit_roots_and_replies_are_never_new_comments(self):
        self.reader.roots[0]["reply_comment_total"] = 2
        self.reader.roots[0]["reply_comment"] = [
            dict(aweme_id="10", cid="21", reply_id="20", isDeleted=1)]
        self.reader.roots.append(dict(item_id=10, cid=30, deleted=True))
        self.reader.replies = [dict(item_id="10", cid="22", root_comment_id="20", is_deleted=True)]
        rows, error = await self.reader.read_work("10")
        self.assertEqual(error, "")
        self.assertEqual([r["cid"] for r in rows], ["20"])
        self.assertEqual(self.reader.deleted, {"21": "20", "22": "20", "30": ""})
        self.reader.roots = self.reader.replies = []
        self.assertEqual(await self.reader.read_work("10"), ([], ""))
        self.assertEqual(self.reader.deleted, {})

    async def test_conflicts_and_unverified_flags_do_not_mark(self):
        for extra in (dict(aweme_id="11"), dict(comment_id="31"), dict(is_deleted=0),
                      dict(item_id_str="12"), dict(reply_id="21"), dict(aweme_id=None)):
            self.reader.roots = [dict({"aweme_id": "10", "cid": "30", "deleted": 1}, **extra)]
            self.assertEqual(await self.reader.read_work("10"), ([], "scope_mismatch"))
            self.assertFalse(self.reader.deleted)
        self.reader.roots = [dict(aweme_id="10", cid="30", deleted=1),
                             dict(aweme_id="10", cid="30", text="live")]
        self.assertEqual(await self.reader.read_work("10"), ([], "invalid_response"))
        self.assertFalse(self.reader.deleted)
        self.reader.roots = [dict(aweme_id="10", cid="30", deleted="1", text="live")]
        self.assertEqual(await self.reader.read_work("10"), (self.reader.roots, ""))
        self.assertFalse(self.reader.deleted)

    async def test_empty_first_page_temporarily_defers_only_that_account_and_parent(self):
        from unittest.mock import AsyncMock
        from mediahub import douyin_comment_read as mod
        import sys
        calls=[]
        roots=[dict(aweme_id="10",cid=i,text="root",reply_comment_total=1) for i in ("20","30")]
        class Wire(Native):
            async def fetch_replies_page(self,work,parent,cursor=0,count=20):
                calls.append(parent)
                self.last_error="empty_body" if parent=="20" else ""
                return dict(status_code=0,comments=[dict(cid="31",aweme_id=work,reply_id=parent,text="response",
                            create_time=1700000000,user=dict(nickname="test"))],has_more=0,total=1)
        class Live(OwnWorkPages,Wire):
            pass
        async def run(owner=(1,0)):
            calls.clear()
            r=Live()
            r.roots=roots
            r.reply_scope=owner
            rows,error=await r.read_work("10")
            return [v["cid"] for v in rows],error,list(calls)
        pacing=SimpleNamespace(PagePacer=lambda _:SimpleNamespace(step=AsyncMock()),jittered_sleep=AsyncMock())
        from collections import OrderedDict
        with patch.dict(sys.modules,{"app.pacing":pacing}),patch.object(mod,"randrange",return_value=0), \
                patch.object(mod,"_EMPTY_THREADS",OrderedDict()):
            first=(["20","30"],"risk_empty_body",["20"])
            self.assertEqual(await run(),first)
            self.assertEqual(await run(),(["20","30","31"],"reply_incomplete",["30"]))
            self.assertEqual(await run((1,1)),first)
            self.assertEqual(await run((2,0)),first)
            roots[0]["reply_comment_total"]=2
            self.assertEqual(await run(),first)
            key=(1,0,"10","20")
            mod._EMPTY_THREADS[key]=(2,0)
            self.assertEqual(await run(),first)
            roots[0].update(reply_comment_total=1,reply_comment=[dict(cid="21",root_comment_id="20",parent_comment_id="20",
                            text="inline",user=dict(nickname="test"),create_time=1700000000)])
            self.assertEqual(await run(),(["20","30","21","31"],"",["30"]))
            roots[0]["reply_comment"][0]["reply_id"]="0"
            self.assertEqual(await run(),first)

    async def test_persist_only_matching_existing_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "notifications.sqlite")
            with patch.dict(os.environ, MEDIAHUB_NOTIFICATION_DB=path), closing(sqlite3.connect(path)) as db:
                db.execute("""CREATE TABLE comment_deleted(platform,account_id,item_id,comment_id,origin,
                               PRIMARY KEY(platform,account_id,item_id,comment_id))""")
                comment = dict(platform="douyin", watch_id=0, aweme_id="10", comment_id="21", reply_to="20")
                existing = [SimpleNamespace(**dict(comment, **extra)) for extra in (
                    dict(watch_id=1), dict(platform="xhs"), dict(reply_to="22"), dict(aweme_id="11"))]
                deleted = {"21": "20", "30": ""}
                save_deleted_comments(7, "10", deleted, existing)
                self.assertFalse(db.execute("SELECT * FROM comment_deleted").fetchall())
                existing.append(SimpleNamespace(**comment))
                for _ in range(2):
                    save_deleted_comments(7, "10", deleted, existing)
                self.assertEqual(db.execute("SELECT * FROM comment_deleted").fetchall(),
                                 [("douyin", 7, "10", "21", "platform")])
