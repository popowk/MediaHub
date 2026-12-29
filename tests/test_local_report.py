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
                    {"1":{"co_created":True,"dou_plus":2409},"2":{"co_created":True,"dou_plus_status":"no_label"},
                     "3":{"dou_plus_status":"unavailable"}})
            with patch("mediahub.report_insights.snapshot",return_value=(*values,"")):
                out=generate(report,SimpleNamespace(source=path))
            for phrase in ("测试抖音账号周报","12 月 20 日","12 月 14 日 00:00 发布","共创 2 条",
                           "4,734","净减粉丝 2 人","询价","DOU+ 带来 2,409 次播放","首页播放 1,980",
                           "较前 7 日增加 399 次","评论 0","累计播放 4,977 次"):
                self.assertIn(phrase,out)
            self.assertEqual(out.count("DOU+"),1)
            for wrong in ("13800000001","其他账户","下期","软件广告","耐用性","6,714","覆盖","未核实","流量来源","上次","补采"):
                self.assertNotIn(wrong,out)
            for detail in ({"dou_plus_status":"unconfirmed"},{"dou_plus":2409,"dou_plus_cached":True},
                           {"dou_plus":0},{"dou_plus":False},{"dou_plus":32,"dou_plus_status":"conflict"}):
                with patch("mediahub.report_insights.snapshot",return_value=({},{"1":detail},"覆盖 3 条。下周快照 2,047")):
                    for style in ("standard","brief","review"):
                        missing=generate(report,SimpleNamespace(source=path),style)
                        for wrong in ("DOU+","覆盖","2,047","账号表现","未核实"):
                            self.assertNotIn(wrong,missing)
            with patch("mediahub.report_insights.snapshot",return_value=({},{"1":{"comments":0}},"")):
                limited=generate(report,SimpleNamespace(source=path))
                brief=generate(report,SimpleNamespace(source=path),"brief")
                review=generate(report,SimpleNamespace(source=path),"review")
            self.assertIn("累计播放 4,977 次。这批作品累计点赞 15。",limited)
            self.assertNotIn("首页播放 4,977",limited)
            self.assertNotIn("逐条复盘",brief)
            self.assertNotIn("####",brief)
            self.assertIn("重点作品",brief)
            self.assertIn("逐条复盘",review)
            self.assertIn("《夜视》播放最高",review)
            self.assertIn("跟进建议",brief)
            self.assertIn("重点跟进询价",brief)
            with patch("mediahub.report_insights.snapshot",return_value=({},{"1":{"bounce_pct":38.47},
                       "2":{"bounce_pct":29.89},"3":{"bounce_pct":50.51}},"")):
                review=generate(report,SimpleNamespace(source=path),"review")
            self.assertIn("比《实测》低 20.62 个百分点",review)
            with self.assertRaises(ValueError):
                generate(report,SimpleNamespace(source=path),"invalid")
            rec={"model":MODEL,"markdown":out}
            self.assertEqual(markdown_bytes(rec).decode().strip(),out.strip())
            self.assertNotIn("AI 运营",printable_html(rec).decode())
            self.assertIn("4,734",printable_html(rec).decode())
            self.assertEqual(printable_html(rec).count(b"<button"),1)
            self.assertTrue(docx_bytes(rec).startswith(b"PK"))

    def test_distinguish_comments_received_and_group_overlapping_advice(self):
        from mediahub.local_report import _sections
        rows=[dict(title=t,comments=0,received=n,create_time=1704153700,bounce_pct=42.5) for t,n in
              (("录像回放 #安装",3),("售后服务",0),("小区门口实测",0),("阳台实测",0))]
        text="".join(_sections(rows,("douyin","1"),{},{}, {}, "standard"))
        self.assertIn("平台显示评论 0 条，本期收到 3 条评论",text)
        self.assertIn("对应时段的录像",text)
        self.assertIn("售后案例",text)
        self.assertNotIn("施工过程",text)
        self.assertEqual(text.count("关键画面"),1)
        self.assertIn("共性建议",text)

    def test_note_reading_after_period_is_dated_and_never_becomes_period_play_count(self):
        from mediahub.metrics import Store
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"creator.db"
            store=Store(Path(tmp)/"metrics.db")
            with closing(sqlite3.connect(path)) as db,db:
                db.executescript("""
                    CREATE TABLE accountwork(id INTEGER,platform,account_id,item_id,desc,create_time,fetched_at,
                                             play_count,like_count,comment_count,collect_count,share_count,status);
                    INSERT INTO accountwork VALUES(1,'xhs',1,'note','笔记',1704153700,NULL,888,1,0,0,0,'');
                """)
            report={"start":"2024-01-02T00:00:00+00:00","end":"2024-01-03T00:00:00+00:00",
                    "accounts":[{"platform":"xhs","account_id":1}]}
            for account,day,n in (("1",1,120),("1",4,137),("2",5,999)):
                store.observe("xhs",account,"note",datetime.fromisoformat(f"2024-01-0{day}T00:00:00+00:00"),
                              {"reads":n},"xhs_creator_note_manager")
            result=generate(report,SimpleNamespace(source=path,store=store))
            self.assertIn("截至 2024 年 1 月 4 日累计阅读 137 次",result)
            for term in ("888","999","播放","覆盖","120","新增阅读"):
                self.assertNotIn(term,result)

    def test_old_comments_local_notices_and_ks_inventory_not_period_growth(self):
        from contextlib import closing
        from mediahub.comment_inbox import CommentInbox
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"source.sqlite"
            inbox=CommentInbox(Path(tmp)/"notices.sqlite")
            with closing(sqlite3.connect(path)) as db,db:
                db.executescript("""
                    CREATE TABLE accountwork(id INTEGER,platform,account_id,item_id,desc,create_time,fetched_at,
                                              play_count,like_count,comment_count,collect_count,share_count,status);
                    CREATE TABLE commentrecord(id INTEGER,platform,watch_id,aweme_id,create_time,text,
                                               comment_id,reply_to,user_nickname);
                    INSERT INTO accountwork VALUES
                      (1,'douyin',1,'old','往期夜视',1600000000,NULL,10,2,2,1,1,''),
                      (2,'douyin',1,'later','保密标题',1704153700,NULL,1111,5,1,1,1,'预约中'),
                      (3,'douyin',1,'shared','重复编号',1600000000,NULL,1,1,1,1,1,''),
                      (4,'douyin',3,'shared','另一账号',1600000000,NULL,1,1,1,1,1,''),
                      (5,'kuaishou',2,'none','无日期',0,NULL,699,4,2,0,0,''),
                      (6,'kuaishou',2,'ks','往期快手',1500000000,NULL,1301,1,1,0,0,''),
                      (7,'kuaishou',2,'abort','已取消',1704153700,NULL,45678,1,1,0,0,'取消预约');
                    INSERT INTO commentrecord VALUES
                      (1,'douyin',0,'old',1704153700,'什么价','a','parent',''),
                      (2,'douyin',0,'old',1704153700,'什么价','a','parent',''),
                      (3,'douyin',1,'old',1704153700,'质保','b',NULL,''),
                      (4,'douyin',0,'later',1704153700,'质保','c',NULL,''),
                      (5,'douyin',0,'old',1704153700,'质保','d',NULL,''),
                      (6,'douyin',0,'shared',1704153700,'质保','e',NULL,''),
                      (8,'douyin',0,'old',1704153710,'','blank',NULL,''),
                      (7,'douyin',0,'old',1704240000,'质保','f',NULL,'');
                """)
            with closing(inbox.connect()) as db,db:
                db.executescript("""
                    CREATE TABLE interaction_event(platform,account_id,note_id,comment_id,event_time,
                        event_id,handled_at,category,title,body,actor);
                    INSERT INTO interaction_event VALUES
                      ('douyin',1,'old','a',1704153700,1,NULL,'mentions','评论','质保',''),
                      ('douyin',1,'old','new',1704153700,2,NULL,'mentions','评论','安装',''),
                      ('douyin',2,'old','other',1704153700,3,NULL,'mentions','评论','质保',''),
                      ('douyin',1,'old','blank',1704153711,5,NULL,'mentions','评论','拖影',''),
                      ('douyin',1,'old','x',1704153700,4,NULL,'mentions','提及','质保','');
                    INSERT INTO comment_deleted VALUES ('douyin',1,'old','d','local');
                """)
            report={"start":"2024-01-02T00:00:00+00:00","end":"2024-01-03T00:00:00+00:00",
                    "accounts":[{"platform":"douyin","account_id":1},
                                {"platform":"kuaishou","account_id":2,"metrics":{
                                    "plays":{"end":1000,"end_covered":1,"total":2}}}],
                    "ks_exclusions":{"2":{"pending":1,"unverified":1,"checked":1704240100}}}
            with patch("mediahub.report_insights.snapshot",return_value=({},{},"")):
                out=generate(report,SimpleNamespace(source=path,comment_inbox=inbox))
            for phrase in ("本期收到 3 条评论","楼中楼 1 条","往期作品收到 3 条","夜视拖影","询价","安装条件"):
                self.assertIn(phrase,out)
            for bad in ("保密标题","1,111","45,678","耐用性","其他账号","预约待发布","1,000","2,000",
                        "699","覆盖","待核实","待补采","通知补充","暂无","取消预约"):
                self.assertNotIn(bad,out)

    def test_788_overview_only_upgrade_does_not_repeat_quality_or_paid_reads(self):
        self._overview_only_upgrade(4)

    def test_missing_paid_counts_require_traffic_panel_evidence(self):
        from mediahub.report_insights import _paid_status
        self.assertEqual(_paid_status("parsed",set(),set()),"unconfirmed")
        self.assertEqual(_paid_status("expanded_parsed",{"source_panel"},set()),"no_label")
        self.assertEqual(_paid_status("missing",{"paid_in_panel"},set()),"unparsed")
        self.assertEqual(_paid_status("parsed",{"dou+投放"},set()),"unconfirmed")
        self.assertEqual(_paid_status("load_error",{"source_panel"},set()),"unavailable")
        self.assertEqual(_paid_status("parsed",{"dou+投放"},{"dou_plus"}),"conflict")
        from mediahub.report_insights import _merge_detail
        prior={"dou_plus":2409,"plays":2562}
        cached=_merge_detail(prior,{"dou_plus_status":"no_label"})
        self.assertEqual(cached,{**prior,"dou_plus_cached":True})
        self.assertEqual(_merge_detail(cached,{"dou_plus":0}),{**prior,"dou_plus":0})
        self.assertEqual(_merge_detail(cached,{"dou_plus":2409}),prior)
        self.assertNotIn("dou_plus_cached",_merge_detail(cached,{"dou_plus_status":"conflict"}))
        conflict=_merge_detail(prior,{"dou_plus_status":"conflict"})
        self.assertEqual(conflict,{"previous_dou_plus":2409,"dou_plus_status":"conflict","plays":2562})
        self.assertEqual(_merge_detail(conflict,{"dou_plus":2409}),prior)

    def test_791_overview_retry_preserves_quality_and_pacing(self):
        self._overview_only_upgrade(7)

    def test_792_home_only_upgrade_keeps_existing_work_details(self):
        self._overview_only_upgrade(8)

    def test_793_summary_retry_keeps_quality_and_does_not_refetch_details(self):
        self._overview_only_upgrade(9)

    def test_795_section_retry_preserves_existing_work_details(self):
        self._overview_only_upgrade(10)

    def test_796_active_overview_retry_keeps_details(self):
        self._overview_only_upgrade(11)

    def test_home_dates_must_be_explicit_and_cover_seven_days(self):
        from mediahub.local_report import rolling_note
        from mediahub.report_analytics import overview_panel
        dates=["2025-02-10","2025-02-16"]
        sample=dict(text="近7日",period="近7日",window=dates,cards=[["播放量","播放量23"],["主页访问量","主页访问量0"]])
        expected=dict(plays=23,visits=0)
        self.assertEqual(overview_panel(sample,*dates,"上周"),(expected,{}))
        self.assertEqual(overview_panel(sample,"2025-02-09","2025-02-15","上周"),({},expected))
        note=rolling_note(dict(checked=1739800000,fields=expected,window=dates))
        self.assertIn("2025-02-10 至 2025-02-16",note)
        bad=["2025-02-10","2025-02-17"]
        self.assertEqual(overview_panel(dict(sample,window=bad),*bad,"上周"),({},expected))
        self.assertNotIn("至 2025-02-17",rolling_note(dict(checked=1739800000,fields=expected,window=bad)))

    def test_798_summary_retry_preserves_existing_traffic(self):
        self._overview_only_upgrade(12)

    def test_existing_report_retries_missing_paid_after_eleven_hours_without_repeating_completed_reads(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            first,last="2025-01-01","2025-01-07"
            key=("douyin","2")
            ids=[str(12345678901234000+i) for i in range(7)]
            quality=dict.fromkeys(ri.QUALITY,1)
            details={i:dict(quality,dou_plus_status="unconfirmed") for i in ids}
            details[ids[0]]=dict(quality,dou_plus=2409)
            details[ids[1]]=dict(quality,dou_plus=0)
            details[ids[2]]=dict(quality,dou_plus_status="no_label")
            details[ids[-1]]=dict(quality)
            rolling={"fields":{"plays":100,"visits":2},"checked":now-11*3600}
            payload=dict(reader=13,home={},rolling=rolling,state="period",details=details)
            with closing(wb.history.connect()) as db,db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.execute("INSERT INTO creator_reports VALUES (?,?,?,?,?)",("2/0",first,last,now-11*3600,ri.json.dumps(payload)))
            def answer(port,path,request,**kwargs):
                self.assertEqual((path,request["start"],request["last"],request["revision"]),
                                 ("/api/mediahub/report-read?account_id=2",first,last,0))
                if call.call_count==1:
                    return {"state":"guarded","signal":"cooldown","retry_at":now+600}
                return {"home":{},"details":{i:dict(quality,dou_plus_status="unconfirmed") for i in request["items"]}}
            with (patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]),
                  patch.object(ri.time,"time",return_value=now) as clock,
                  patch.object(ri,"published",return_value=[{"key":key,"item_id":i} for i in ids]),
                  patch.object(ri.catalog,"call",side_effect=answer) as call):
                ri.resume_recent(wb).join(5)
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=600
                ri.resume_recent(wb).join(5)
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=300
                ri.resume_recent(wb).join(5)
                self.assertEqual([c.args[2]["items"] for c in call.call_args_list],
                                 [ids[3:6],ids[3:6],ids[6:]])
                clock.return_value+=12*3600
                self.assertIsNone(ri.resume_recent(wb))
                with closing(wb.history.connect()) as db:
                    saved=ri.json.loads(db.execute("SELECT payload FROM creator_reports").fetchone()[0])
                self.assertEqual(saved["paid_checked"],ids[3:])
                self.assertEqual(saved["rolling"],rolling)
                self.assertFalse(saved["home"])
                self.assertEqual(saved["details"][ids[0]]["dou_plus"],2409)
                self.assertEqual(saved["details"][ids[1]]["dou_plus"],0)
                self.assertNotIn("dou_plus",saved["details"][ids[-1]])

    def test_flat_table_recheck_only_dispatches_eligible_published_works_in_latest_period(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        first,last="2025-12-14","2025-12-20"
        now=int(datetime.fromisoformat("2025-12-27T12:00:00+08:00").timestamp())
        stamp=int(datetime.fromisoformat(first+"T12:00:00+08:00").timestamp())
        ids=[str(12345678901234000+i) for i in range(15)]
        quality=dict.fromkeys(ri.QUALITY,1)
        details={i:dict(quality,dou_plus_status="unconfirmed") for i in ids}
        for i,status in zip(ids[4:8],("no_label","no_tab","unparsed","unavailable")):
            details[i]["dou_plus_status"]=status
        details[ids[8]]=dict(quality,dou_plus=2409)
        details[ids[9]]=dict(quality,dou_plus=0)
        details[ids[10]].pop("average_seconds")
        details[ids[11]]["previous_dou_plus"]=99
        details[ids[12]].pop("dou_plus_status")
        # Two plausible cached candidates now belong to a scheduled work and another account.
        old=dict(reader=14,state="period",home={},rolling={"fields":{"plays":100}},details=details,paid_checked=ids)
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source=Path(tmp)/"source.db",upstream_port=9000,xhs_auto_token="fixture")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            with closing(sqlite3.connect(wb.source)) as db,db:
                db.executescript("""CREATE TABLE douyinaccount(id INTEGER,platform,login_revision);
                    INSERT INTO douyinaccount VALUES (2,'douyin',0),(3,'douyin',0);
                    CREATE TABLE accountwork(id INTEGER,platform,account_id,item_id,desc,create_time,fetched_at,
                                 play_count,like_count,comment_count,collect_count,share_count,status);""")
                for n,i in enumerate(ids):
                    db.execute("INSERT INTO accountwork VALUES (?,'douyin',?,?,'',?,NULL,0,0,0,0,0,?)",
                               (n,3 if n==14 else 2,i,stamp-n,"预约中" if n==13 else "已发布"))
            with closing(wb.history.connect()) as db,db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                for account,a,b,age in (("2/0",first,last,11),("2/0","2025-12-07","2025-12-13",10),("2/1",first,last,9)):
                    db.execute("INSERT INTO creator_reports VALUES (?,?,?,?,?)",(account,a,b,now-age*3600,ri.json.dumps(old)))
            def saved():
                with closing(wb.history.connect()) as db:
                    return ri.json.loads(db.execute("SELECT payload FROM creator_reports WHERE account='2/0' AND first=?",(first,)).fetchone()[0])
            def answer(port,path,request,**kwargs):
                self.assertEqual((path,request["start"],request["last"],request["revision"]),
                                 ("/api/mediahub/report-read?account_id=2",first,last,0))
                self.assertTrue(set(request["items"])<=set(saved()["paid_table_checked"]))
                if call.call_count==1:
                    return {"state":"guarded","signal":"cooldown","retry_at":now+600}
                return {"state":"period","details":{i:({"dou_plus":23} if i==ids[0] else details[i]) for i in request["items"]}}
            with (patch.object(ri.time,"time",return_value=now) as clock,
                  patch.object(ri.catalog,"call",side_effect=answer) as call):
                ri.resume_recent(wb).join(5)
                self.assertEqual(saved()["paid_table_checked"],ids[13:])
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=600
                ri.resume_recent(wb).join(5)
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=300
                ri.resume_recent(wb).join(5)
                self.assertEqual([c.args[2]["items"] for c in call.call_args_list],[ids[:3],ids[:3],ids[3:4]])
                self.assertEqual(saved()["paid_table_checked"],ids[13:]+ids[:4])
                self.assertEqual(saved()["details"][ids[0]],dict(quality,dou_plus=23))
                self.assertEqual(saved()["rolling"],old["rolling"])
                self.assertEqual(saved()["paid_checked"],ids)
                self.assertEqual({i:saved()["details"][i] for i in ids[1:]},{i:details[i] for i in ids[1:]})
                # Local catalog mismatches were retired without a platform request.
                clock.return_value+=12*3600
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,3)
                # A pre-upgrade table pass can leave a lazy source unmounted.
                # One viewport visit may inspect only the remaining gaps.
                legacy=saved()
                legacy.pop("paid_view_checked")
                with closing(wb.history.connect()) as db,db:
                    db.execute("UPDATE creator_reports SET payload=? WHERE account='2/0' AND first=?",
                               (ri.json.dumps(legacy),first))
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],ids[1:4])
                self.assertEqual(saved()["paid_view_checked"],ids[13:]+ids[1:4])
                self.assertEqual(saved()["paid_table_checked"],legacy["paid_table_checked"])
                clock.return_value+=12*3600
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,4)
                # Only pre-upgrade, already visited, still unresolved source
                # views qualify. The upgraded pass cannot re-enter itself.
                legacy=saved()
                legacy.pop("paid_source_checked")
                with closing(wb.history.connect()) as db,db:
                    db.execute("UPDATE creator_reports SET payload=? WHERE account='2/0' AND first=?",
                               (ri.json.dumps(legacy),first))
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],ids[1:4])
                self.assertEqual(saved()["paid_source_checked"],ids[13:]+ids[1:4])
                self.assertEqual(saved()["paid_view_checked"],legacy["paid_view_checked"])
                clock.return_value+=12*3600
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,5)

    def test_table_recheck_rejects_unknown_evidence_and_consumed_reservations(self):
        from mediahub import report_insights as ri
        work="12345678901234567"
        detail={**dict.fromkeys(ri.QUALITY,1),"dou_plus_status":"unconfirmed"}
        old=dict(reader=14,details={work:detail},paid_checked=[work])
        self.assertEqual(ri._table_recheck_items(old),[work])
        self.assertFalse(ri._viewport_items(old))
        checked=dict(old,paid_table_checked=[work])
        self.assertEqual(ri._viewport_items(checked),[work])
        for update in ({"paid_view_checked":[work]},{"paid_checked":[]},{"paid_table_checked":"invalid"},
                       {"details":{work:dict(detail,dou_plus=0)}},{"details":{work:dict(detail,previous_dou_plus=1)}},
                       {"details":{work:dict(detail,dou_plus_status="no_label")}}):
            self.assertFalse(ri._viewport_items(dict(checked,**update)))
        for update in ({"reader":13},{"paid_checked":[]},{"paid_checked":"invalid"},
                       {"paid_table_checked":[work]},{"paid_table_checked":[work]*31},
                       {"details":{work:dict(detail,dou_plus=0)}},{"details":{work:dict(detail,bounce_pct=None)}}):
            with self.subTest(update=update):
                self.assertEqual(ri._table_recheck_items(dict(old,**update)),[])

    def test_table_recheck_restart_skips_reserved_works_and_stops_on_access_failures(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        now=2_000_000_000
        works=[str(12345678901234000+i) for i in range(7)]
        details={i:dict(dict.fromkeys(ri.QUALITY,1),dou_plus_status="unconfirmed") for i in works}
        old=dict(reader=14,state="reading",paid_table_retry=True,paid_checked=works,
                 paid_table_checked=works[:3],home={},details=details)
        failures={"2":"limited","4":"verification","6":"identity"}
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="fixture")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            with closing(wb.history.connect()) as db,db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                for account in failures:
                    db.execute("INSERT INTO creator_reports VALUES (?,'2025-12-14','2025-12-20',?,?)",
                               (account+"/0",now-600,ri.json.dumps(old)))
            def answer(port,path,request,**kwargs):
                self.assertEqual(request["items"],works[3:6])
                return {"state":failures[path.rsplit("=",1)[1]]}
            rows=[{"key":("douyin",account),"item_id":i} for account in failures for i in works]
            with (patch.object(ri.time,"time",return_value=now) as clock,
                  patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]),
                  patch.object(ri,"published",return_value=rows),patch.object(ri.catalog,"call",side_effect=answer) as call):
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_count,3)
                clock.return_value+=12*3600
                self.assertIsNone(ri.resume_recent(wb))
            with closing(wb.history.connect()) as db:
                for account,raw in db.execute("SELECT account,payload FROM creator_reports"):
                    saved=ri.json.loads(raw)
                    self.assertEqual(saved["state"],failures[account.split("/")[0]])
                    self.assertEqual(saved["paid_table_checked"],works[:6])
                    self.assertNotIn("retry_at",saved)
                    self.assertEqual(saved["details"],details)

    def test_paid_recheck_resumes_three_accounts_in_their_own_report_periods(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            targets=[("2","2025-01-01","2025-01-07","12345678901234002"),
                     ("4","2025-01-08","2025-01-14","12345678901234004"),
                     ("6","2025-01-15","2025-01-21","12345678901234006")]
            with closing(wb.history.connect()) as db,db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                for account,first,last,item in targets:
                    fields=dict.fromkeys(ri.QUALITY,1)
                    if account!="4":
                        fields["dou_plus_status"]="unconfirmed"
                    prior=dict(reader=13,state="period",home={},details={item:fields})
                    if account=="6":
                        prior["rolling"]={"checked":now-39600,"fields":{"plays":10,"visits":1}}
                    db.execute("INSERT INTO creator_reports VALUES (?,?,?,?,?)",
                               (account+"/0",first,last,now-39600-int(account),ri.json.dumps(prior)))
            works=[{"key":("douyin",a),"item_id":i} for a,_,_,i in targets]
            with (patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]),
                  patch.object(ri.time,"time",return_value=now),
                  patch.object(ri,"published",return_value=works),
                  patch.object(ri.catalog,"call",return_value={"home":{},"details":{}}) as call):
                for account,first,last,item in targets:
                    ri.resume_recent(wb).join(5)
                    self.assertEqual(call.call_args.args[1],"/api/mediahub/report-read?account_id="+account)
                    self.assertEqual(call.call_args.args[2],dict(start=first,last=last,items=[item],revision=0))
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,3)

    def _overview_only_upgrade(self,reader):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            item="12345678901234567"
            key=("douyin","2")
            previous={"reader":reader,"state":"period","home":{},"details":{item:dict.fromkeys(ri.QUALITY,1)}}
            with closing(wb.history.connect()) as db, db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.execute("INSERT INTO creator_reports VALUES ('2/0','2025-01-01','2025-01-07',?,?)",
                           (now-900,ri.json.dumps(previous)))
            with patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]), \
                 patch.object(ri.time,"time",return_value=now) as clock, \
                 patch.object(ri,"published",return_value=[{"key":key,"item_id":item}]), \
                 patch.object(ri.catalog,"call",side_effect=[
                     {"state":"guarded","signal":"probe_gap","retry_at":now+300},
                     {"home":{},"details":{}}]) as call:
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],[])
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=300
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],[])
                clock.return_value+=900
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(ri.snapshot(wb,key,datetime(2025,1,1),datetime(2025,1,7))[1],previous["details"])

    def test_789_upgrade_resumes_missing_paid_only_once(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            done="12345678901234567"
            missing="22345678901234567"
            key=("douyin","2")
            details={done:dict.fromkeys(ri.TRAFFIC,1),missing:dict.fromkeys(ri.QUALITY,1)}
            previous={"reader":5,"state":"period","home":{},"details":details}
            with closing(wb.history.connect()) as db,db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.execute("INSERT INTO creator_reports VALUES ('2/0','2025-01-01','2025-01-07',?,?)",
                           (now-900,ri.json.dumps(previous)))
            with (patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]),
                  patch.object(ri.time,"time",return_value=now) as clock,
                  patch.object(ri,"published",return_value=[{"key":key,"item_id":i} for i in details]),
                  patch.object(ri.catalog,"call",return_value={"home":{},"details":{missing:{"dou_plus":12}}}) as call):
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],[missing])
                clock.return_value+=3600
                self.assertIsNone(ri.resume_recent(wb))
                cached=ri.snapshot(wb,key,datetime(2025,1,1),datetime(2025,1,7))[1]
                self.assertEqual(cached[done],details[done])
                self.assertEqual(cached[missing],dict(details[missing],dou_plus=12))

    def test_revision_separates_reports_after_login_change(self):
        from mediahub.report_insights import _key
        when=datetime.fromisoformat("2026-12-14T00:00:00+08:00")
        wb=SimpleNamespace(source="fixture")
        with patch("mediahub.report_insights.catalog.rows",side_effect=[[{"login_revision":0}],[{"login_revision":1}],[]]):
            args=(wb,("douyin","2"),when,when)
            self.assertNotEqual(_key(*args),_key(*args))
            self.assertIsNone(_key(*args))

    def test_creator_guarded_page_and_late_header(self):
        import asyncio
        from contextlib import nullcontext
        from unittest.mock import Mock, AsyncMock
        from mediahub.report_insights import read_creator
        item="1234567890123456789"
        body=dict(revision=1,start="2026-12-14",last="2026-12-20",items=[item])
        account=SimpleNamespace(platform="douyin",status="active",storage_state=True,douyin_id="owner",login_revision=1)
        db=Mock()
        db.get.return_value=account
        runtime=Mock(open_browsers={})
        page=Mock()
        page.evaluate=AsyncMock(return_value={})
        page.get_by_text.return_value.filter.return_value=page.get_by_text.return_value
        runtime.browser.new_page=AsyncMock(return_value=page)
        runtime.browser.finish_page=AsyncMock()
        async def goto(url,**kwargs):
            page.url=url
            return SimpleNamespace(status=200)
        page.goto=goto
        page.wait_for_timeout=AsyncMock()
        shell=Mock(inner_text=AsyncMock(side_effect=["载入中","抖音号：owner","明细","明细"]))
        app=Mock(count=AsyncMock(return_value=1),inner_text=AsyncMock(side_effect=[
            "载入中","2026-12-14 至 2026-12-20\n播放量 100\n作品评论 0","平均播放时长 12秒","平均播放时长 12秒"]))
        page.locator=lambda name:shell if name=="body" else SimpleNamespace(first=app)
        page.get_by_text.return_value.count=AsyncMock(side_effect=TimeoutError())
        async def guard(a,k,f,fn,**kwargs):
            return await fn()
        runtime.engine.guarded_read_pair=guard
        leases=Mock()
        leases._lease_is_alive.return_value=False
        def read():
            return asyncio.run(read_creator(1,body,runtime,lambda:nullcontext(db),None,leases,"light"))
        runtime.engine.risk.preflight.return_value=SimpleNamespace(allowed=False,signal="blocked")
        self.assertEqual(read(),{"state":"guarded"})
        runtime.browser.new_page.assert_not_called()
        runtime.engine.risk.preflight.return_value=SimpleNamespace(allowed=True)
        result=read()
        self.assertEqual(result["home"],{"plays":100,"comments":0})
        self.assertEqual(result["details"][item]["average_seconds"],12)
        self.assertEqual(result["state"],"interrupted")
        runtime.browser.finish_page.assert_awaited_once()
        shell.inner_text=AsyncMock(return_value="抖音号：other")
        self.assertEqual(read(),{"state":"identity"})
        app.count=AsyncMock(return_value=0)
        header="抖音号\n：\u200bowner 复制\n2026-12-14 至 2026-12-20\n播放量 29"
        shell.inner_text=AsyncMock(side_effect=[header,"平均播放时长 8秒","平均播放时长 8秒"])
        page.get_by_text.return_value.count=AsyncMock(return_value=0)
        result=read()
        self.assertEqual(result["home"],{"plays":29})
        self.assertEqual(result["details"][item],{"average_seconds":8,"dou_plus_status":"no_tab"})
        self.assertNotIn("dou_plus",result["details"][item])
        app.count=AsyncMock(return_value=1)
        app.inner_text=AsyncMock(side_effect=["加载中","平均播放时长 9秒","平均播放时长 9秒"])
        shell.inner_text=AsyncMock(side_effect=[header,"平均播放时长 9秒","平均播放时长 9秒"])
        self.assertEqual(read()["home"],{"plays":29})
        app.count=AsyncMock(return_value=0)
        tab=Mock()
        more=Mock()
        for control in (tab,more):
            control.filter.return_value=control
            control.count=AsyncMock(return_value=1)
            control.is_visible=AsyncMock(return_value=True)
            control.evaluate=AsyncMock(return_value=True)
            control.click=AsyncMock()
        page.get_by_text=lambda label,**kw:tab if label=="流量分析" else more
        owned=Mock(count=AsyncMock(return_value=1))
        owned.get_by_text.return_value=more
        prior_locator=page.locator
        page.locator=lambda name:owned if name.startswith("[id=") else prior_locator(name)
        page.evaluate=AsyncMock(side_effect=[{},{},{},
            {"tabActive":True,"paneId":"stats","panel":"完播率 12%\n2s跳出率 30%"},
            {"tabActive":True,"paneId":"stats","panel":"额外流量 DOU+投放 10次播放"}])
        shell.inner_text=AsyncMock(side_effect=[header,"播放量 70","平均播放时长 8秒",
            "完播率 12%\n2s跳出率 30%","额外流量 DOU+投放 10次播放"])
        self.assertEqual(read()["details"][item],{"plays":70,"average_seconds":8,"completion_pct":12,
                                                 "bounce_pct":30,"dou_plus":10})
        more.click.assert_awaited_once()
        tab.click.assert_awaited_once()
        page.evaluate=AsyncMock(side_effect=[{},{},{},
            {"tabActive":True,"flatTraffic":True,"activePane":True,"sourceVisible":True,
             "panel":"平均播放时长 9秒\n完播率 12%\n2s跳出率 30%\n额外流量\nDOU+投放 321次播放"}])
        shell.inner_text=AsyncMock(side_effect=[header,"播放量 70","播放量 70","其他面板 DOU+投放 999次播放"])
        self.assertEqual(read()["details"][item],{"plays":70,"average_seconds":9,"completion_pct":12,
                                                 "bounce_pct":30,"dou_plus":321})
        # The authorized view can have a separate labelled paid metric,
        # while the work panel contains only the retention fields.
        page.evaluate=AsyncMock(side_effect=[{},{},{},
            {"tabActive":True,"flatTraffic":True,"activePane":True,"paidMarker":True,
             "paidBinding":"paired","paidRow":True,"cards":[["dou+投放","dou+投放2,409次播放"]],
             "panel":"平均播放时长 9秒\n完播率 12%\n2s跳出率 30%"}])
        shell.inner_text=AsyncMock(side_effect=[header,"播放量 3000","播放量 3000","其他面板 DOU+投放 999次播放"])
        with self.assertLogs("mediahub.report_insights",level="INFO") as logs:
            self.assertEqual(read()["details"][item]["dou_plus"],2409)
        self.assertTrue(any("paid=True" in msg and "binding=paired" in msg for msg in logs.output))
        page.locator=prior_locator
        for evidence,expected in (({"paneId":"active","panel":"流量来源\nDOU+投放\n占比20%"},"unparsed"),
                                  ({"paneId":"active","panel":"流量来源\n自然流量"},"no_label"),
                                  ({"activePane":True,"panel":"来源分布\nDOU+投放\n占比20%"},"unparsed"),
                                  ({"activePane":True,"tabActive":True,"sourceVisible":True,"paidRow":True,
                                    "playColumn":False,"paidShare":True,"panel":"来源\nDOU+投放\n7%"},"unparsed"),
                                  ({"activePane":True,"flatTraffic":True,"sourceMarker":True,"sourceLayout":"share_rows",
                                    "sourceVisible":True,"sourceHeading":True,"sourceBreakdown":True,"panel":""},"no_label"),
                                  ({"activePane":True,"flatTraffic":True,"sourceMarker":True,"sourceLayout":"multiple_titles","panel":""},"unconfirmed"),
                                  ({"activePane":True,"flatTraffic":True,"sourceMarker":True,"sourceLayout":"fixture_private_title","panel":""},"unconfirmed"),
                                  ({"tabActive":True},"unconfirmed"),
                                  ({},"unconfirmed")):
            shell.inner_text=AsyncMock(side_effect=[header,"播放量 200","播放量 200"]+["其他面板\nDOU+投放 999次播放"]*3)
            page.evaluate=AsyncMock(side_effect=[{}, {}, {}]+[evidence]*3)
            more.count=AsyncMock(return_value=0)
            prior_locator=page.locator
            page.locator=lambda name:more if name.startswith("[id=") or name=='div[id^="garfish_app_for_creator_mono_pc"]' else prior_locator(name)
            with self.assertLogs("mediahub.report_insights",level="INFO") as logs:
                sample=read()["details"][item]
            self.assertEqual(sample,{"plays":200,"dou_plus_status":expected})
            if evidence.get("paidShare"):
                self.assertTrue(any("tab_active=True play_column=False paid_share=True" in msg for msg in logs.output))
            if "sourceLayout" in evidence:
                layout=evidence["sourceLayout"]
                expected_layout="-" if layout=="fixture_private_title" else layout
                self.assertTrue(any("source_layout="+expected_layout in msg for msg in logs.output))
                self.assertFalse(any("fixture_private_title" in msg for msg in logs.output))
            page.locator=prior_locator
        page.evaluate=AsyncMock(return_value={})
        tab.click.reset_mock()
        shell.inner_text=AsyncMock(side_effect=[header,"平均播放时长 8秒\n完播率 12%\n2s跳出率 30%\nDOU+投放 2,409次播放"])
        self.assertEqual(read()["details"][item],{"average_seconds":8,"completion_pct":12,"bounce_pct":30,"dou_plus":2409})
        tab.click.assert_not_awaited()
        tab.click.side_effect=TimeoutError()
        for overlay,expected in (("安全验证","verification"),("请先登录","login"),("访问频繁","limited"),
                                 ("抖音号：other","identity"),("播放量 70","interrupted")):
            shell.inner_text=AsyncMock(side_effect=[header,"播放量 70","播放量 70",overlay])
            stopped=read()
            self.assertEqual(stopped["state"],expected)
            self.assertEqual(stopped.get("signal"),"detail_timeout" if expected=="interrupted" else None)
        tab.click.side_effect=None
        shell.inner_text=AsyncMock(return_value="创作者中心")
        self.assertEqual(read(),{"state":"account_missing"})
        shell.inner_text=AsyncMock(return_value="请先登录")
        self.assertEqual(read(),{"state":"login"})
        shell.inner_text=AsyncMock(return_value="安全验证")
        self.assertEqual(read(),{"state":"verification"})
        page.goto=AsyncMock(return_value=SimpleNamespace(status=429))
        self.assertEqual(read(),{"state":"limited"})
        page.goto=goto
        account.uid="77"
        body["items"]=[]
        import sys
        profile=Mock(url="https://creator.douyin.com/aweme/v1/web/user/profile/self/",status=200)
        profile.request.frame=page.main_frame
        profile.body=AsyncMock(return_value=b"{}")
        auth=Mock()
        page.on.side_effect=lambda name,listener:listener(profile)
        shell.inner_text=AsyncMock(return_value="2026-12-14 至 2026-12-20\n播放量 33")
        with patch.dict(sys.modules,{"app.platforms.douyin.auth":auth}):
            auth.parse_self_profile_response.return_value=({"uid":"77"},"")
            self.assertEqual(read()["home"],{"plays":33})
            auth.parse_self_profile_response.return_value=({"uid":"78"},"")
            self.assertEqual(read(),{"state":"identity"})
            for url in ("https://creator.douyin.com/aweme/v1/web/user/profile/other/",
                        "https://www.douyin.com/aweme/v1/web/user/profile/self/"):
                profile.url=url
                self.assertEqual(read(),{"state":"account_missing"})

    def test_pacing_survives_restart_and_caches_only_verified_fields(self):
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        first=datetime.fromisoformat("2026-12-14T00:00:00+08:00")
        last=datetime.fromisoformat("2026-12-20T00:00:00+08:00")
        key=("douyin","2")
        item="1234567890123456789"
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.stop_event.wait.return_value=False
            with patch.object(ri,"period",return_value=(first,last,last,None)), \
                 patch.object(ri,"scope",return_value={key:{}}), \
                 patch.object(ri,"published",return_value=[{"key":key,"item_id":item}]), \
                 patch.object(ri,"_key",return_value=("2/0","2026-12-14","2026-12-20")), \
                 patch.object(ri.time,"time",return_value=2_000_000_000) as clock, \
                 patch.object(ri.catalog,"call",side_effect=[{"state":"pacing","after":20,"signal":"kind_gap"},
                        {"state":"pacing","after":70,"signal":"operation_pacing"},
                        {"state":"guarded","retry_at":2_000_001_000,"signal":"cooldown"},
                        {"home":{},"details":{item:{"plays":321},"other":{"plays":777}}}]) as call:
                wb.upstream_status.status.return_value={"ready":True}
                ri.request_insights(wb,{}).join(5)
                wb.stop_event.wait.assert_not_called()
                self.assertEqual(call.call_count,1)
                self.assertIn("后自动复查",ri.collection_note(wb,key,first,last))
                for deadline in (60,180,1000):
                    clock.return_value=2_000_000_000+deadline-1
                    self.assertIsNone(ri.resume_recent(wb))
                    ri.request_insights(wb,{}).join(5)
                    clock.return_value+=1
                    ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_count,4)
                self.assertEqual(ri.cached(wb,key,first,last),({},{item:{"plays":321}}))
                self.assertIn("未核实所选周期",ri.collection_note(wb,key,first,last))
                ri.request_insights(wb,{}).join(5)
                self.assertEqual(call.call_count,4)

    def test_resume_recent_empty_report_once_and_only_same_login(self):
        from contextlib import closing
        from unittest.mock import Mock
        import time
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=int(time.time())
            with closing(wb.history.connect()) as db, db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.executemany("INSERT INTO creator_reports VALUES (?,'2025-01-01','2025-01-07',?,?)",
                    [("2/0",now-900,"{}"),("3/1",now-900,"{}"),("4/0",now-900,'{"state":"guarded"}'),
                     ("5/0",now-90000,"{}"),("6/0",now-15,"{}"),
                     ("7/0",now-900,'{"state":"guarded","retry_at":%d}'%(now+900))])
            with patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]), \
                 patch.object(ri,"published",return_value=[]), \
                 patch.object(ri.catalog,"call",return_value={"home":{"plays":10},"details":{}}) as call:
                ri.resume_recent(wb).join(5)
                self.assertIsNone(ri.resume_recent(wb))
                call.assert_called_once()
                self.assertEqual(call.call_args.args[1],"/api/mediahub/report-read?account_id=2")
                self.assertEqual(call.call_args.args[2]["last"],"2025-01-07")
                with patch.object(ri.time,"time",return_value=now+901):
                    with closing(wb.history.connect()) as db, db:
                        db.execute("DELETE FROM creator_reports WHERE account='6/0'")
                    call.return_value={"state":"guarded","retry_at":now+1800}
                    ri.resume_recent(wb).join(5)
                    self.assertEqual(call.call_count,2)
                    self.assertEqual(call.call_args.args[1],"/api/mediahub/report-read?account_id=7")
                with patch.object(ri.time,"time",return_value=now+3600):
                    self.assertIsNone(ri.resume_recent(wb))

    def test_upgrade_retries_only_latest_empty_legacy_report_and_only_once(self):
        from contextlib import closing
        from unittest.mock import Mock
        import time
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=int(time.time())
            empty='{"home":{},"details":{},"state":"identity"}'
            with closing(wb.history.connect()) as db, db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.executemany("INSERT INTO creator_reports VALUES (?,'2025-01-01','2025-01-07',?,?)",
                    [("2/0",now-160000,empty),("3/1",now-160000,empty),
                     ("4/0",now-160000,'{"home":{"plays":1},"details":{},"state":"guarded"}'),
                     ("5/0",now-800000,empty),("6/0",now-160000,'{"home":{},"details":{},"state":"guarded"}')])
                db.execute("INSERT INTO creator_reports VALUES ('2/0','2024-12-01','2024-12-07',?,?)",(now-180000,empty))
            with patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]), \
                 patch.object(ri,"published",return_value=[]), \
                 patch.object(ri.catalog,"call",return_value={"state":"identity"}) as call:
                ri.resume_recent(wb).join(5)
                self.assertEqual({x.args[1].split("=")[-1] for x in call.call_args_list},{"2","6"})
                with patch.object(ri.time,"time",return_value=now+4000):
                    self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,2)

    def test_783_stranded_and_partial_reports_finish_in_bounded_batches(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            ids=[str(10**17+i) for i in range(7)]
            rows=[{"key":("douyin","6"),"item_id":v} for v in ids]
            with closing(wb.history.connect()) as db, db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.executemany("INSERT INTO creator_reports VALUES (?,'2025-01-01','2025-01-07',?,?)",[
                    ("2/0",now-700,'{"reader":2,"state":"pacing","home":{},"details":{}}'),
                    ("6/0",now-600,ri.json.dumps({"reader":2,"state":"period","home":{},
                                                "details":{v:{"likes":5} for v in ids[:3]}})),
                    ("4/0",now-500,'{"reader":2,"state":"guarded","retry_at":2000050000}'),
                    ("9/1",now-600,'{"reader":2,"state":"pacing"}')])
            def result(port,path,body,**kw):
                return {"home":{},"details":{v:{"completion_pct":23} for v in body["items"]}}
            with patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]), \
                 patch.object(ri.time,"time",return_value=now) as clock, \
                 patch.object(ri,"published",return_value=rows), \
                 patch.object(ri.catalog,"call",side_effect=result) as call:
                for _ in range(3):
                    ri.resume_recent(wb).join(5)
                    self.assertIsNone(ri.resume_recent(wb))
                    clock.return_value+=300
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,4)
                batches=[c.args[2]["items"] for c in call.call_args_list if c.args[1].endswith("=6")]
                self.assertEqual(list(map(len,batches)),[3,3,1])
                self.assertEqual(sorted(sum(batches,[])),ids)
                _,details,note=ri.snapshot(wb,("douyin","6"),datetime(2025,1,1),datetime(2025,1,7))
                self.assertIn("有观看质量指标 7 条",note)
                self.assertEqual(details[ids[0]],{"likes":5,"completion_pct":23})

    def test_resume_784_partial_report_and_continue_after_timeout(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            ids=[str(10**17+i) for i in range(4)]
            key=("douyin","6")
            rows=[{"key":key,"item_id":v} for v in ids]
            known={ids[0]:dict.fromkeys(ri.TRAFFIC,0),ids[1]:{"dou_plus":2409},ids[2]:{"plays":70}}
            previous={"reader":3,"state":"interrupted","home":{},"details":known}
            with closing(wb.history.connect()) as db, db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.execute("INSERT INTO creator_reports VALUES ('6/0','2025-01-01','2025-01-07',?,?)",
                           (now-900,ri.json.dumps(previous)))
                db.execute("INSERT INTO creator_reports VALUES ('7/0','2025-01-01','2025-01-07',?,?)",
                           (now-900,ri.json.dumps(dict(previous,state="verification"))))
            probe={"checked":now,"fields":{"plays":1980,"visits":126,"comments":0,"net_followers":-2}}
            with patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]), \
                 patch.object(ri.time,"time",return_value=now) as clock, \
                 patch.object(ri,"published",return_value=rows), \
                 patch.object(ri.catalog,"call",side_effect=[
                     {"state":"interrupted","signal":"detail_timeout","completed":1,"rolling":probe,
                      "details":{ids[3]:{"plays":1}}},
                     {"home":{},"details":{ids[1]:{"average_seconds":10},ids[2]:{"bounce_pct":0}}}]) as call:
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],[ids[3],ids[1],ids[2]])
                clock.return_value+=299
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=1
                ri.resume_recent(wb).join(5)
                self.assertEqual(call.call_args.args[2]["items"],[ids[1],ids[2]])
                clock.return_value+=3600
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,2)
                home,details,note=ri.snapshot(wb,key,datetime(2025,1,1),datetime(2025,1,7))
                self.assertEqual(home,{})
                self.assertEqual(details[ids[1]],{"dou_plus":2409,"average_seconds":10})
                self.assertEqual(details[ids[2]],{"plays":70,"bounce_pct":0})
                self.assertIn("账号首页近 7 天快照",note)
                self.assertIn("播放 1,980",note)
                self.assertIn("评论 0",note)
                self.assertIn("不计入本期合计",note)

    def test_790_report_bridge_keeps_prior_data_and_resumes_once(self):
        from contextlib import closing
        from unittest.mock import Mock
        from mediahub import report_insights as ri
        from urllib.error import URLError
        with tempfile.TemporaryDirectory() as tmp:
            wb=Mock(source="fixture",upstream_port=9000,xhs_auto_token="test")
            wb.history.connect.side_effect=lambda:sqlite3.connect(Path(tmp)/"history.db")
            wb.stop_event.is_set.return_value=False
            wb.upstream_status.status.return_value={"ready":True}
            now=2_000_000_000
            key=("douyin","2")
            done="12345678901234567"
            missing="22345678901234567"
            prior={done:dict.fromkeys(ri.TRAFFIC,1),missing:dict.fromkeys(ri.QUALITY,1)}
            with closing(wb.history.connect()) as db,db:
                db.execute("CREATE TABLE creator_reports(account,first,last,checked,payload,PRIMARY KEY(account,first,last))")
                db.execute("INSERT INTO creator_reports VALUES ('2/0','2025-01-01','2025-01-07',?,?)",
                    (now-900,ri.json.dumps(dict(reader=6,state="unavailable",home={},details=prior))))
            with (patch.object(ri.catalog,"rows",return_value=[{"login_revision":0}]),
                  patch.object(ri.time,"time",return_value=now) as clock,
                  patch.object(ri,"published",return_value=[{"key":key,"item_id":i} for i in prior]),
                  patch.object(ri.catalog,"call",side_effect=[URLError(TimeoutError()),TimeoutError()]) as call):
                ri.resume_recent(wb).join(5)
                self.assertGreater(call.call_args.kwargs["timeout"],80)
                self.assertEqual(call.call_args.args[2]["items"],[missing])
                clock.return_value+=599
                self.assertIsNone(ri.resume_recent(wb))
                clock.return_value+=1
                ri.resume_recent(wb).join(5)
                clock.return_value+=3600
                self.assertIsNone(ri.resume_recent(wb))
                self.assertEqual(call.call_count,2)
                self.assertEqual(ri.snapshot(wb,key,datetime(2025,1,1),datetime(2025,1,7))[1],prior)

    def test_timeout_retry_budget_and_conflicts(self):
        from mediahub import report_insights as ri
        previous={}
        for expected in (300,900,None):
            payload={"state":"interrupted"}
            ri._next_attempt(payload,dict(payload,signal="detail_timeout"),previous,1000)
            self.assertEqual(payload.get("retry_at"),1000+expected if expected else None)
            previous=payload
        data={"completion_pct":10,"average_seconds":10}
        conflicts=set()
        ri._accumulate(data,{"completion_pct":20,"dou_plus":0},conflicts)
        ri._accumulate(data,{"completion_pct":10},conflicts)
        self.assertEqual(data,{"average_seconds":10,"dou_plus":0})

    def test_deferral_budget_does_not_overrule_platform(self):
        from mediahub import report_insights as ri
        decision=SimpleNamespace(signal="manual_review_required")
        self.assertEqual(ri._deferred(decision),{"state":"verification"})
        payload={}
        ri._next_attempt(payload,{"state":"pacing","after":70,"signal":"kind_gap"},
                         {"deferrals":ri._MAX_DEFERRALS},1000)
        self.assertEqual(payload["state"],"paused")
        self.assertNotIn("retry_at",payload)

    def test_reading_snapshot_shows_timestamp_and_coverage(self):
        from mediahub.local_report import reading_note
        text=reading_note({"one":{"end_at":"2026-12-24T02:57:19+00:00","end":1234},
                           "two":{"end_at":"2026-12-24T02:57:19+00:00","end":0},"three":{}})
        for marker in ("2/3","1,234","2026-12-24 10:57","不代表本期新增"):
            self.assertIn(marker,text)

    def test_week_preset_is_not_a_rolling_seven_days(self):
        from mediahub.report_insights import _preset
        today=datetime.fromisoformat("2026-12-24").date()
        self.assertEqual(_preset("2026-12-14","2026-12-20",today),"上周")
        self.assertEqual(_preset("2026-12-17","2026-12-23",today),"")
        self.assertEqual(_preset("2026-12-23","2026-12-23",today),"昨日")

    def test_account_identity(self):
        from mediahub.report_insights import _self_match
        expected=("video_123","42","secret")
        self.assertTrue(_self_match({"uid":"42","sec_uid":"secret"},expected))
        self.assertFalse(_self_match({"uid":"42","sec_uid":"other"},expected))
        self.assertFalse(_self_match({"uid":"43","sec_uid":"secret"},expected))
        self.assertFalse(_self_match({"uid":"42","unique_id":"other"},expected))
        self.assertIsNone(_self_match({"unique_id":"video_123"},expected))
        self.assertTrue(matches("抖音号：video_123","video_123"))
        self.assertTrue(matches("抖音号：\nvideo_123\u00a0| 复制","video_123"))
        self.assertFalse(matches("抖音号：video_123\n抖音号：***","video_123"))
        self.assertFalse(matches("抖音号：video_1234","video_123"))
        self.assertFalse(matches("抖音号：video_123\n抖音号：other","video_123"))
