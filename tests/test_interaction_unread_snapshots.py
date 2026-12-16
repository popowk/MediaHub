import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mediahub.interaction_probe import InteractionProbe, sample_resident, count_page


class UnreadSnapshotTest(unittest.TestCase):
    def test_count_only_explore_page_and_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            page=Mock()
            page.url="https://www.xiaohongshu.com/explore"
            page.is_closed.return_value=False
            page.evaluate=AsyncMock(return_value={"counts":{"mentions":0,"likes":3,"connections":False,"unreadCount":4,"private":100}})
            context=SimpleNamespace(pages=[page])
            seen={}
            asyncio.run(sample_resident(context,path,5,lambda:True,seen))
            page.evaluate.assert_not_awaited()
            probe.configure(True)
            asyncio.run(sample_resident(context,path,5,lambda:True,seen))
            page.goto.assert_not_called()
            page.reload.assert_not_called()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(dict(db.execute("SELECT category,count FROM interaction_unread")),{"mentions":0,"likes":3,"unreadCount":4})
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_probe").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0],0)
            with patch("mediahub.catalog.accounts",return_value=[{"id":5,"platform":"xhs","status":"active","alias":"测试号"}]):
                result=probe.list(None)
                self.assertEqual(result["pending"],0)
                self.assertEqual(len(result["unread_snapshots"]),3)
                self.assertEqual(probe.list(None,account="6")["unread_snapshots"],[])
            self.assertFalse(count_page("https://www.xiaohongshu.com.evil/explore"))
            self.assertFalse(count_page("https://www.xiaohongshu.com/user/profile/abc"))

    def test_douyin_explicit_totals_are_not_guessed_from_groups_or_other_counts(self):
        from mediahub.interaction_probe import douyin_unread
        self.assertEqual(douyin_unread({"data":{"unread_count":0}}),{"unreadCount":0})
        self.assertEqual(douyin_unread({"unreadCount":9,"data":{"unread_count":9}}),{"unreadCount":9})
        for payload in (
                {"data":{"interactive_group":[{"count":30}]}},
                {"data":{"count":12}},
                {"unread_count":3,"data":{"unreadCount":4}},
                {"unread_count":True},{"unread_count":"7"},
                {"code":5,"data":{"unread_count":2}},
                {"notice_list":[],"unread_count":6}):
            self.assertEqual(douyin_unread(payload),{},payload)
