import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from mediahub import catalog


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source=Path(self.tmp.name)/"upstream.db"
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                CREATE TABLE douyinaccount (id INTEGER PRIMARY KEY,platform TEXT,nickname TEXT,alias TEXT,group_name TEXT,status TEXT,account_role TEXT,follower_count INTEGER,aweme_count INTEGER,cookie TEXT);
                INSERT INTO douyinaccount VALUES(1,'douyin','one','alias','group','active','hybrid',100,5,'secret-cookie');
                INSERT INTO douyinaccount VALUES(2,'douyin','publish','','','active','publish',1,1,'secret-cookie');
                INSERT INTO douyinaccount VALUES(3,'youtube','other','','','active','hybrid',1,1,'secret-cookie');
                CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT,media_type TEXT,create_time INTEGER,fetched_at TEXT,status TEXT,play_count INTEGER,like_count INTEGER,comment_count INTEGER,share_count INTEGER,collect_count INTEGER,raw_json TEXT);
                INSERT INTO accountwork VALUES(1,'douyin',1,'work','camera','video',100,'2026-12-09','',20,2,0,0,0,'secret-payload');
                CREATE TABLE keywordcollectionjob(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,keywords TEXT,status TEXT,current_step TEXT,content_count INTEGER,comment_count INTEGER,error_count INTEGER,created_at TEXT,finished_at TEXT,source_type TEXT);
                INSERT INTO keywordcollectionjob VALUES(1,'douyin',1,'["camera"]','done','done',1,0,0,'2026-12-09',NULL,'keyword');
                INSERT INTO keywordcollectionjob VALUES(2,'douyin',1,'[]','done','done',1,0,0,'2026-12-09',NULL,'creator');
                CREATE TABLE keywordcollectioncontent(id INTEGER PRIMARY KEY,job_id INTEGER,platform TEXT,keyword TEXT,aweme_id TEXT,desc TEXT,author_name TEXT,media_type TEXT,create_time INTEGER,like_count INTEGER,comment_count INTEGER,collected_comment_count INTEGER,xsec_token TEXT);
                INSERT INTO keywordcollectioncontent VALUES(1,1,'douyin','camera','work','camera','author','video',100,2,0,0,'secret-token');
                INSERT INTO keywordcollectioncontent VALUES(2,2,'douyin','camera','work2','camera','author','video',100,2,0,0,'secret-token');
            """)

    def test_only_allowlisted_columns_and_platforms(self):
        accounts=catalog.accounts(self.source)
        self.assertEqual([r["id"] for r in accounts],[2,1])
        self.assertNotIn("secret",str(accounts))
        self.assertEqual(len(catalog.works(self.source,"douyin","1","camera")),1)
        self.assertNotIn("secret",str(catalog.works(self.source)))
        self.assertEqual(len(catalog.jobs(self.source)),1)
        self.assertEqual(len(catalog.results(self.source,1)),1)
        self.assertEqual(catalog.results(self.source,2),[])
        self.assertNotIn("secret",str(catalog.results(self.source,1)))
        with self.assertRaises(ValueError):
            catalog.accounts(self.source,"youtube")

    def test_keyword_payload_is_restricted(self):
        with patch("mediahub.catalog.call",return_value={"id":42}) as call:
            result=catalog.keyword_task(self.source,8000,{"platform":"douyin","account_id":1,
                "keywords":["camera","camera"],"limit":10,"download_media":True,"source_type":"creator"})
            self.assertEqual(result["job_id"],42)
            self.assertEqual(call.call_args.args[1],"/api/collections")
            sent=call.call_args.args[2]
            self.assertFalse(sent["download_media"])
            self.assertEqual(sent["source_type"],"keyword")
            self.assertEqual(sent["keywords"],["camera"])
            self.assertEqual(sent["max_comments_per_content"],0)
            with self.assertRaises(ValueError):
                catalog.keyword_task(self.source,8000,{"platform":"douyin","account_id":2,"keywords":["camera"]})
            self.assertEqual(call.call_count,1)

    def test_sync_active_own_account_only(self):
        with patch("mediahub.catalog.call",return_value={"ok":True,"queued":True,"task_key":"works_sync:1"}) as call:
            self.assertTrue(catalog.sync_account(self.source,8000,1)["accepted"])
            self.assertEqual(call.call_args.args[1],"/api/accounts/1/works/sync?async_mode=true")
            with self.assertRaises(ValueError):
                catalog.sync_account(self.source,8000,3)
            self.assertEqual(call.call_count,1)

    def test_login_whitelist_and_poll_redaction(self):
        token="a"*32
        with patch("mediahub.catalog.call",return_value={"task_id":token}) as call:
            self.assertEqual(catalog.login_start(self.source,8000,{"platform":"douyin","scope":"creator"})["task_id"],token)
            self.assertEqual(call.call_args.args[1],"/api/login/creator/start")
            catalog.login_start(self.source,8000,{"account_id":1})
            self.assertEqual(call.call_args.args[1],"/api/accounts/1/relogin/start?scope=auto")
            with self.assertRaises(ValueError):
                catalog.login_start(self.source,8000,{"platform":"youtube"})
            with self.assertRaises(ValueError):
                catalog.login_start(self.source,8000,{"platform":"tiktok","scope":"creator"})
        with patch("mediahub.catalog.call",return_value={"status":"confirmed","profile_status":"ok","cookie":"secret"}) as call:
            r=catalog.login_poll(8000,token)
            self.assertEqual(r,{"status":"confirmed","profile_status":"ok"})
            self.assertEqual(call.call_args.kwargs["method"],"GET")
            with self.assertRaises(ValueError):
                catalog.login_poll(8000,"../../private")

    def test_account_metadata_only(self):
        with patch("mediahub.catalog.call",return_value={"ok":True}) as call:
            self.assertTrue(catalog.account_meta(self.source,8000,{"account_id":1,"alias":"新备注","group_name":"运营","cookie":"secret","account_role":"publish"})["saved"])
            self.assertEqual(call.call_args.kwargs["method"],"PUT")
            self.assertEqual(call.call_args.args[2],{"alias":"新备注","group_name":"运营"})
            with self.assertRaises(ValueError):
                catalog.account_meta(self.source,8000,{"account_id":3,"alias":"other"})
