from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from mediahub.metrics import Store
from mediahub.report import build_report, export_csv, build_comparison, comparison_window, interaction_rate


def day(n):
    return datetime(2026, 12, n, tzinfo=timezone.utc)


class ReportTest(unittest.TestCase):
    def test_elapsed_schedule_and_draft_are_not_publications(self):
        from mediahub.metrics import publication_state
        for state in ("预约","待发布","定时中","已定时发布","scheduled","pending-publish",
                      "预约已取消","审核中","发布失败","草稿"):
            self.assertNotEqual(publication_state(100,state,now=200),"published",state)
        self.assertEqual(publication_state(100,"已发布","1970-01-01 00:01:39",now=200),"unconfirmed")
        self.assertEqual(publication_state(100,"已发布","1970-01-01 00:01:41",now=200),"published")

    def test_confirmed_publication_window_not_observation_window(self):
        from contextlib import closing
        from mediahub.metrics import instant
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            for item in ("prior","start","end","scheduled","cancelled","unconfirmed","undated","held"):
                store.observe("douyin","1",item,day(3),{"plays":7},"official")
            store.observe("douyin","1","late",day(5),{"plays":999},"official")
            store.observe("douyin","2","orphan",day(3),{"plays":999},"official")
            with closing(store.connect()) as db,db:
                db.executemany("INSERT INTO work_publication VALUES('douyin','1',?,?,?)",
                    [(name,"published",instant(day(n))) for name,n in
                     (("prior",1),("start",2),("late",3),("missing",3),("end",4))]+
                    [(state,state,"") for state in ("scheduled","cancelled","unconfirmed","undated")]+
                    [("held","creator_scheduled","")])
            report=build_report(store,day(2),day(4))
            self.assertEqual({w["item_id"] for w in report["works"]},{"start","late","missing"})
            self.assertEqual((report["work_count"],report["totals"]["plays"]["end"]),(3,7))
            self.assertEqual(report["totals"]["plays"]["end_covered"],1)
            self.assertEqual(report["works"][-1]["published_at"],instant(day(2)))
            csv=export_csv(report).decode("utf-8-sig")
            self.assertIn("发布时间UTC",csv)
            self.assertNotIn("scheduled",csv)
            self.assertNotIn("999",csv)
            calendar=build_comparison(store,day(2),day(4),weekly_now=day(10),include_calendar=True)["calendar"]
            self.assertEqual(calendar["total"]["totals"]["plays"]["end"],1013)
            self.assertEqual(calendar["this-week"]["totals"]["plays"]["total"],0)

    def test_read_subtotal_and_playback_have_separate_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"metrics.sqlite")
            store.observe_batch([("xhs","5",str(n),day(1),{"likes":None},"creatorhub_accountwork")
                                 for n in range(174)])
            for n,count in enumerate((0,4,5,6,7,8,24)):
                store.observe("xhs","5",str(n),day(2),{"reads":count},"xhs_creator_note_manager")
            data=build_report(store,day(1),day(3))["platforms"][0]["metrics"]
            self.assertEqual((data["reads"]["end"],data["reads"]["end_covered"],data["reads"]["total"]),(54,7,174))
            self.assertIsNone(data["plays"]["end"])
            self.assertEqual(data["reads"]["covered"],0)

    def test_coverage_filter_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "m.db")
            for item, account, n, plays, likes in [
                ("=unsafe", "a", 1, 10, 5), ("=unsafe", "a", 2, 50, 3),
                ("v2", "b", 2, 99, None), ("v3", "c", 3, 100, 100),
            ]:
                store.observe("douyin", account, item, day(n),
                              {"plays": plays, "likes": likes}, "official")
            store.observe("xhs", "a", "v4", day(1), {"reads": 5}, "official")
            store.observe("xhs", "a", "v4", day(2), {"reads": 9}, "official")
            r = build_report(store, day(1), day(2))
            self.assertEqual(r["work_count"], 3)
            self.assertEqual(r["account_count"], 3)
            self.assertEqual(r["totals"]["plays"]["delta"], 40)
            self.assertEqual(r["totals"]["plays"]["covered"], 1)
            self.assertEqual(r["totals"]["reads"]["delta"], 4)
            self.assertEqual(r["totals"]["likes"]["delta"], -2)
            self.assertIsNone(r["totals"]["shares"]["delta"])
            filtered = build_report(store, day(1), day(2), "douyin", "a")
            self.assertEqual(filtered["work_count"], 1)
            csv = export_csv(filtered).decode("utf-8-sig")
            self.assertIn("'=unsafe", csv)
            self.assertIn("decreased", csv)

    def test_single_snapshot_exposes_cumulative_without_inventing_growth(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "m.db")
            store.observe("douyin", "1", "first", day(2), {"plays": 120, "likes": 0}, "official")
            store.observe("douyin", "1", "second", day(2), {"plays": 80}, "official")
            store.observe("xhs", "2", "third", day(2), {"reads": 50}, "official")
            r = build_report(store, day(1), day(3))
            self.assertEqual(r["totals"]["plays"]["end"], 200)
            self.assertEqual(r["totals"]["plays"]["end_covered"], 2)
            self.assertEqual(r["totals"]["plays"]["covered"], 0)
            self.assertIsNone(r["totals"]["plays"]["delta"])
            self.assertEqual(r["totals"]["likes"]["end"], 0)
            self.assertIsNone(r["totals"]["shares"]["end"])
            self.assertEqual(r["totals"]["shares"]["end_covered"], 0)
            self.assertEqual(r["accounts"][0]["metrics"]["plays"]["end"], 200)
            self.assertEqual(r["platforms"][0]["metrics"]["plays"]["end"], 200)

    def test_beijing_weekly_totals_and_missing_baseline(self):
        from mediahub.report import weekly_windows
        now=datetime(2026,12,10,2,tzinfo=timezone.utc)
        previous,monday,local=weekly_windows(now)
        self.assertEqual(previous.astimezone(timezone.utc),datetime(2026,11,29,16,tzinfo=timezone.utc))
        self.assertEqual(monday.astimezone(timezone.utc),datetime(2026,12,6,16,tzinfo=timezone.utc))
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            store.observe("douyin","1","existing",previous,{"plays":50},"official")
            store.observe("douyin","1","existing",monday,{"plays":100},"official")
            store.observe("douyin","1","existing",now,{"plays":150},"official")
            store.observe("douyin","1","new",now,{"plays":200},"official")
            store.observe("xhs","2","other",now,{"plays":900},"official")
            report=build_comparison(store,monday,now,"douyin","1",weekly_now=now)
            weekly=report["weekly"]
            self.assertEqual(weekly["timezone"],"Asia/Shanghai")
            self.assertTrue(weekly["current_partial"])
            prev=weekly["previous"]["totals"]["plays"]
            cur=weekly["current"]["totals"]["plays"]
            self.assertEqual((prev["end"],prev["delta"],prev["covered"]),(100,50,1))
            self.assertEqual((cur["end"],cur["delta"],cur["covered"],cur["end_covered"]),(350,50,1,2))
            # A first-ever snapshot this week must not invent last-week data.
            single=build_comparison(store,monday,now,"xhs","2",weekly_now=now)["weekly"]
            self.assertIsNone(single["previous"]["totals"]["plays"]["end"])
            self.assertEqual(single["current"]["totals"]["plays"]["end"],900)
            self.assertIsNone(single["current"]["totals"]["plays"]["delta"])
            self.assertNotIn("percent",cur)
            self.assertEqual(weekly["current"]["end"],now.isoformat(timespec="microseconds"))

    def test_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = build_report(Store(Path(tmp) / "m.db"), day(1), day(2))
            self.assertEqual(r["work_count"], 0)
            self.assertIsNone(r["totals"]["plays"]["delta"])

    def test_matched_period_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Store(Path(tmp)/"m.db")
            for n,v in [(1,10),(2,20),(3,40)]:
                s.observe("douyin","private","matched",day(n),{"plays":v},"source")
            for n,v in [(1,100),(2,110),(3,105)]:
                s.observe("douyin","private","decrease",day(n),{"plays":v},"source")
            for n,v in [(2,10),(3,1000)]:
                s.observe("xhs","new","new",day(n),{"plays":v},"source")
            for n,v in [(1,5),(2,5),(3,10)]:
                s.observe("xhs","old","zero",day(n),{"likes":v},"source")
            r=build_comparison(s,day(2),day(3),mode="previous")
            self.assertEqual(r["comparison"]["totals"]["plays"]["matched"],1)
            self.assertEqual(r["comparison"]["totals"]["plays"]["current"],20)
            self.assertEqual(r["comparison"]["totals"]["plays"]["previous"],10)
            self.assertEqual(r["comparison"]["totals"]["plays"]["percent"],100.0)
            self.assertIsNone(r["comparison"]["totals"]["likes"]["percent"])
            self.assertEqual(len(r["platforms"]),2)
            self.assertIn("周期比较",export_csv(r).decode("utf-8-sig"))
            self.assertNotIn("comparison",build_comparison(s,day(2),day(3)))

    def test_year_comparison_leap_day(self):
        a=datetime(2024,2,29,tzinfo=timezone.utc)
        b=datetime(2024,3,1,tzinfo=timezone.utc)
        x,y=comparison_window(a,b,"year")
        self.assertEqual(x,datetime(2023,2,28,tzinfo=timezone.utc))
        self.assertEqual(y,datetime(2023,3,1,tzinfo=timezone.utc))

    def test_rankings_require_aligned_complete_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Store(Path(tmp)/"m.db")
            for item,final in [("full",{"plays":200,"likes":20,"comments":5,"shares":3,"favorites":2}),
                               ("missing",{"plays":400,"likes":20}),
                               ("decreased",{"plays":50,"likes":1})]:
                s.observe("douyin","a",item,day(1),{"plays":100,"likes":10,"comments":1,"shares":1,"favorites":1},"official")
                s.observe("douyin","a",item,day(2),final,"official")
            r=build_report(s,day(1),day(2))
            self.assertEqual([x["item_id"] for x in r["rankings"]["plays"]["rows"]],["missing","full"])
            self.assertEqual(r["rankings"]["interaction_rate"]["eligible"],1)
            self.assertAlmostEqual(r["rankings"]["interaction_rate"]["rows"][0]["value"],17.0)

    def test_group_and_multi_account_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Store(Path(tmp)/"m.db")
            directory={("douyin","1"):{"alias":"private-account","group_name":"private-group"},
                       ("xhs","2"):{"alias":"other","group_name":"private-group"},
                       ("douyin","3"):{"group_name":"unselected"}}
            for p,a,vals in [("douyin","1",[100,120,160]),("xhs","2",[10,20,50]),("douyin","3",[1,10,1000])]:
                for i,v in enumerate(vals,1):
                    s.observe(p,a,"work",day(i),{"plays":v},"official")
            keys={("douyin","1"),("xhs","2")}
            r=build_comparison(s,day(2),day(3),mode="previous",account_keys=keys,directory=directory)
            self.assertEqual(r["account_count"],2)
            self.assertEqual(r["totals"]["plays"]["delta"],70)
            self.assertEqual(r["account_groups"][0]["metrics"]["plays"]["delta"],70)
            self.assertEqual(r["comparison"]["account_groups"][0]["metrics"]["plays"]["previous"],30)
            self.assertEqual(len(r["comparison"]["accounts"]),2)
            self.assertIn("private-group",export_csv(r).decode("utf-8-sig"))
            from mediahub.ai import evidence
            import json
            encoded=json.dumps(evidence(r),ensure_ascii=False)
            self.assertNotIn("private-",encoded)
            self.assertNotIn("account_id",encoded)
            self.assertIn("分组1",encoded)
            empty=build_comparison(s,day(2),day(3),account_keys=set(),directory=directory)
            self.assertEqual(empty["work_count"],0)

    def test_large_scope_and_tied_top_k(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            rows=[]
            for n in range(40):
                item=f"work-{n:03d}"
                rows.extend([("douyin","a",item,day(1),{"plays":1},"source"),
                             ("douyin","a",item,day(2),{"plays":2},"source")])
            store.observe_batch(rows)
            keys={("douyin",str(n)) for n in range(1500)}|{("douyin","a")}
            r=build_comparison(store,day(1),day(2),mode="previous",account_keys=keys)
            self.assertEqual(r["work_count"],40)
            self.assertEqual(r["totals"]["plays"]["delta"],40)
            top=r["rankings"]["plays"]
            self.assertEqual(top["eligible"],40)
            self.assertEqual([x["item_id"] for x in top["rows"]],[f"work-{n:03d}" for n in range(20)])
            self.assertEqual(build_report(store,day(1),day(2),account_keys=set())["work_count"],0)

    def test_five_period_calendar_totals_use_scoped_snapshots_and_beijing_boundaries(self):
        now=datetime(2026,12,10,2,tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"m.db")
            for stamp,value in [
                (datetime(2026,10,31,16,tzinfo=timezone.utc),10),
                (datetime(2026,11,29,16,tzinfo=timezone.utc),30),
                (datetime(2026,11,30,16,tzinfo=timezone.utc),40),
                (datetime(2026,12,6,16,tzinfo=timezone.utc),70),
                (now,90),
            ]:
                store.observe("douyin","1","existing",stamp,{"plays":value},"official")
            store.observe("douyin","1","new",now,{"plays":100},"official")
            store.observe("xhs","2","other",now,{"plays":999},"official")
            r=build_comparison(store,day(1),now,"douyin","1",weekly_now=now,include_calendar=True)
            c=r["calendar"]
            self.assertEqual(c["total"]["totals"]["plays"]["end"],190)
            self.assertEqual([c[p]["totals"]["plays"]["delta"] for p in
                              ("this-week","last-week","this-month","last-month")],[20,40,50,30])
            self.assertEqual(c["this-month"]["start"],"2026-11-30T16:00:00.000000+00:00")
            self.assertEqual(c["last-month"]["start"],"2026-10-31T16:00:00.000000+00:00")
            self.assertIsNone(c["this-week"]["totals"]["likes"]["delta"])
            self.assertEqual(c["this-week"]["totals"]["plays"]["covered"],1)
            boundary=datetime(2026,12,6,16,tzinfo=timezone.utc)
            c=build_comparison(store,day(1),boundary,"douyin","1",
                weekly_now=boundary,include_calendar=True)["calendar"]
            self.assertEqual(c["total"]["totals"]["plays"]["end"],70)
            self.assertIsNone(c["this-week"]["totals"]["plays"]["delta"])
