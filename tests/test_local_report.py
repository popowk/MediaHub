from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sqlite3
import tempfile
import unittest
from mediahub.local_report import generate, MODEL
from mediahub.report_insights import matches
from mediahub.exports import printable_html,docx_bytes
from mediahub.history import markdown_bytes


class LocalReportTests(unittest.TestCase):
    def test_report_scopes_and_feedback(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"fixture.db"
            db=sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE accountwork(id INTEGER,platform,account_id,item_id,desc,create_time,fetched_at,
                                         play_count,like_count,comment_count,collect_count,share_count);
                CREATE TABLE commentrecord(platform,watch_id,aweme_id,create_time,text);
            """)
            start="2026-12-14T00:00:00+08:00"
            end="2026-12-21T00:00:00+08:00"
            t=int(datetime.fromisoformat(start).timestamp())
            for i,title,account,plays,stamp in [(1,"夜视",2,2562,t),(2,"布线",2,2172,t+2),
                    (3,"实测",2,243,t+3),(4,"其他账户",3,950,t),(5,"下期",2,88,t+604800)]:
                db.execute("INSERT INTO accountwork VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           (i,"douyin",account,str(i),title,stamp,None,plays,5,0,0,0))
            db.execute("INSERT INTO commentrecord VALUES('douyin',0,'1',?,'什么价格 13800000001')",(t,))
            db.execute("INSERT INTO commentrecord VALUES('douyin',0,'4',?,'广告')",(t,))
            db.commit()
            db.close()
            report={"start":start,"end":end,"accounts":[{"platform":"douyin","account_id":"2","account_name":"测试"}]}
            values=({"plays":1980,"plays_change":399,"comments":0,"net_followers":-2},
                    {"1":{"co_created":True,"dou_plus":2409},"2":{"co_created":True}})
            with patch("mediahub.report_insights.cached",return_value=values):
                out=generate(report,SimpleNamespace(source=path))
            for phrase in ("测试抖音账号周报","12 月 20 日","共创 2 条","4,734","6,714","净减粉丝 2 人","询价",
                           "DOU+ 播放 未核实","评论 0","评论 未核实"):
                self.assertIn(phrase,out)
            for wrong in ("13800000001","其他账户","下期","软件广告","耐用性"):
                self.assertNotIn(wrong,out)
            rec={"model":MODEL,"markdown":out}
            self.assertEqual(markdown_bytes(rec).decode().strip(),out.strip())
            self.assertNotIn("AI 运营",printable_html(rec).decode())
            self.assertIn("6,714",printable_html(rec).decode())
            self.assertEqual(printable_html(rec).count(b"<button"),1)
            self.assertTrue(docx_bytes(rec).startswith(b"PK"))

    def test_revision_separates_reports_after_login_change(self):
        from mediahub.report_insights import _key
        when=datetime.fromisoformat("2026-12-14T00:00:00+08:00")
        wb=SimpleNamespace(source="fixture")
        with patch("mediahub.report_insights.catalog.rows",side_effect=[[{"login_revision":0}],[{"login_revision":1}],[]]):
            args=(wb,("douyin","2"),when,when)
            self.assertNotEqual(_key(*args),_key(*args))
            self.assertIsNone(_key(*args))

    def test_account_identity(self):
        self.assertTrue(matches("抖音号：video_123","video_123"))
        self.assertFalse(matches("抖音号：video_1234","video_123"))
        self.assertFalse(matches("抖音号：video_123\n抖音号：other","video_123"))
