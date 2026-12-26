import unittest

from mediahub.report_analytics import detail, home


class DouyinVisibleAnalyticsTests(unittest.TestCase):
    def test_home_binds_dates_and_keeps_metric_units_separate(self):
        text = """数据周期：2026.12.01 — 12.07
播放量
1,281
较前7日
−26
主页访问次数：80
主页访客数：60
新增粉丝数：12
净增粉丝：-3
总粉丝数：888
点赞量：0
评论数：9
分享量：7
收藏数：3"""
        self.assertEqual(home(text, "2026-12-01", "2026-12-07"), {
            "plays": 1281, "plays_change": -26, "visits": 80, "followers": 12,
            "net_followers": -3, "likes": 0, "comments": 9, "shares": 7, "favorites": 3,
        })
        self.assertEqual(home(text, "2026-12-02", "2026-12-07"), {})

    def test_home_requires_one_unambiguous_explicit_period(self):
        for period in ("近7天", "12.01-12.07", "对比周期\n2026-12-01 至 2026-12-07",
                       "标题中提到 2026-12-01 至 2026-12-07",
                       "2026-12-01 至 2026-12-07\n2026-11-01 至 2026-11-07",
                       "2026-12-01 至 2026-12-32"):
            with self.subTest(period=period):
                self.assertEqual(home(period + "\n播放量 100", "2026-12-01", "2026-12-07"), {})
        split = "日期：2026年12月1日\n至\n2026年12月7日\n播放量：9"
        self.assertEqual(home(split, "2026-12-01", "2026-12-07"), {"plays": 9})
        self.assertEqual(home(split, "2026-12-07", "2026-12-01"), {})
        self.assertEqual(home(split, "20261201", "2026-12-07"), {})

    def test_home_does_not_promote_percent_or_other_metric_change_to_plays(self):
        period = "2026-12-01~2026-12-07\n"
        for body in ("播放量 70\n较前7日 +20%", "播放量 70\n点赞量 9\n较前7日 +8",
                     "播放量 70\n播放量较前7日 88"):
            with self.subTest(body=body):
                self.assertNotIn("plays_change", home(period + body, "2026-12-01", "2026-12-07"))
        self.assertEqual(home(period + "播放量较前7日增减：+180", "2026-12-01", "2026-12-07"),
                         {"plays_change": 180})

    def test_work_metrics_respect_units_and_explicit_evidence(self):
        text = """播放次数：1002
视频完播率 45.25%
2秒跳出率
8.7％
平均观看时长
1分02.5秒
DOU+带来的播放次数：17
是否共创作品：是
主页访问量：7
涨粉量：2"""
        self.assertEqual(detail(text), {"plays": 1002, "completion_pct": 45.25, "bounce_pct": 8.7,
                                       "average_seconds": 62.5, "dou_plus": 17, "co_created": True,
                                       "visits": 7, "followers": 2})
        self.assertEqual(detail("作品类型：非共创作品\nDOU+播放量：0"), {"co_created": False, "dou_plus": 0})
        self.assertEqual(detail("平均播放时长（秒）：2.75"), {"average_seconds": 2.75})
        self.assertEqual(detail("平均播放时长：0秒\n完播率：0%"), {"average_seconds": 0.0, "completion_pct": 0.0})

    def test_visible_traffic_card_and_units(self):
        self.assertEqual(detail("额外流量 DOU+投放 2,850次播放\n平均播放时长 10s\n2 s 跳出率 31.55%"),
                         {"dou_plus":2850,"average_seconds":10,"bounce_pct":31.55})
        self.assertEqual(detail("DOU+ 投放\n100\n次播放\n平均观看时长 01:02"),{"dou_plus":100,"average_seconds":62})
        from mediahub.report_analytics import traffic_cards
        self.assertEqual(detail("DOU+ 投放 带来 2,409 次播放"),{"dou_plus":2409})
        self.assertEqual(traffic_cards("",[("DOU+投放","DOU+投放播放量：2,409次")]),{"dou_plus":2409})
        self.assertEqual(detail("DOU+投放 贡献0次播放"),{"dou_plus":0})
        for text in ("DOU+投放 带来 5人","DOU+投放播放量 10%","DOU+投放播放量 2.3万","DOU+投放\n100元", "DOU+投放 60%", "DOU+投放 300", "DOU+投放金额 60次播放",
                     "标题中的DOU+投放 17次播放", "DOU+投放 70次播放\nDOU+播放量 71"):
            self.assertNotIn("dou_plus",detail(text))
        from mediahub.report_analytics import selected_home
        self.assertEqual(selected_home("播放量 20\n主页访问量 5"),{"plays":20,"visits":5})
        for marker in ("12.14-12.20","近7天","过去 7 日","2026年12月13日"):
            self.assertEqual(selected_home(marker+"\n播放量 1"),{})

    def test_units_in_separate_elements_and_reversed_cards(self):
        from mediahub.report_analytics import traffic_cards
        values={"completion_pct":4.26,"average_seconds":10,"bounce_pct":31.55,"dou_plus":2409}
        self.assertEqual(detail("完播率\n4.26\n%\n平均播放时长10\n秒\n2 s 跳出率\n31.55\n％\nDOU+投放 2409次播放"),values)
        self.assertEqual(traffic_cards("",[["完播率","4.26%完播率"],["2s跳出率","31.55%2s跳出率"],
            ["平均播放时长","10s平均播放时长"],["dou+投放","dou+投放2409次播放"]]),values)
        self.assertEqual(detail("平均播放时长（s） 14\n完播率(%) 3.56\n2秒跳出率(%) 50.64"),
                         {"average_seconds":14,"completion_pct":3.56,"bounce_pct":50.64})
        for label,card in (("完播率","5s完播率60%"),("完播率","完播率3%4%"),("平均播放时长","12平均播放时长"),
                           ("DOU+投放","DOU+投放13元"),("DOU+投放","DOU+投放13"),("DOU+投放","DOU+投放13%")):
            self.assertEqual(traffic_cards("",[(label,card)]),{})
        self.assertEqual(traffic_cards("完播率 4%",[["完播率","7%完播率"]]),{})
        conflicts=set()
        self.assertEqual(traffic_cards("完播率 4%\n完播率 7%",[["完播率","4%完播率"]],conflicts),{})
        self.assertEqual(conflicts,{"completion_pct"})

    def test_calendar_and_rolling_home_are_never_combined(self):
        from mediahub.report_analytics import overview_panel,selected_home
        self.assertEqual(selected_home("播放量 100\n较前7日 +12.5%\n作品点赞 0"),{"plays":100,"likes":0})
        probe=dict(text="近 7 天\n播放量\n1.2万\n主页访问量 126\n净增粉丝 -2",
                   period="近7天",cards=[("播放量","播放量1.2万")])
        def parse(p):
            return overview_panel(p,"2026-12-14","2026-12-20","上周")
        self.assertEqual(parse(probe),({},{"plays":"1.2万","visits":126,"net_followers":-2}))
        for bad in ("上周","2026-12-10 至 2026-12-16","近30天","12.10-12.16"):
            self.assertEqual(parse(dict(probe,text=probe["text"]+"\n"+bad)),({},{}))
        selected=dict(text="上周\n播放量 100\n较前7日 +12.5%\n主页访问量 126",period="上周")
        self.assertEqual(home("近7天\n播放量 900\n主页访问量 12\n趋势\n2026-12-14 至 2026-12-20",
                              "2026-12-14","2026-12-20"),{})
        self.assertEqual(parse(selected),({},{}))
        self.assertEqual(parse(dict(selected,selected=True)),({"plays":100,"visits":126},{}))

    def test_missing_rounded_ambiguous_labels_or_conflicts_are_not_evidence(self):
        text = """播放量：1.2万
点赞量：12
点赞数：13
收藏数：--
评论量：1,23
主页访客数：70
五秒完播率：60%
2秒跳出率：110%
完播率：12
平均播放时长：1分98秒
DOU+投放金额：200
DOU+流量占比：26%
作品类型：原创作品
欢迎大家参与共创，使用DOU+"""
        self.assertEqual(detail(text), {})
        self.assertEqual(detail("播放量：0\n播放次数：--"), {})
        self.assertEqual(detail("是否共创：是\n是否共创作品：否"), {})
        self.assertEqual(detail("赞 \n100\n作品类型：原创作品\n播放量 -1"), {})
        self.assertEqual(detail(None), {})


if __name__ == "__main__":
    unittest.main()
