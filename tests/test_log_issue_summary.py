import json
import unittest
from mediahub.logs import log_issue_summary


def event(stamp, record, level="INFO", kind="detail"):
    return f"2026-12-16 {stamp},000 {level} {kind} "+json.dumps(record,ensure_ascii=False)


class LogIssueSummaryTest(unittest.TestCase):
    def test_preview_needs_same_account_parser_success_in_the_observed_second(self):
        import time
        stamp=int(time.mktime(time.strptime("2026-12-16 17:00:00","%Y-%m-%d %H:%M:%S")))
        common=dict(task="interaction_collect",platform="douyin",stage="finished",account_id=6)
        preview=event("17:00:10",dict(common,http_status=200,category="notifications",rows_count=20,
            http_observation="list_preview",observation_origin="current_observation",observed_at=stamp),
            kind="interaction detail")
        ok=dict(common,interaction_phase="automation",interaction_auto="ok",verified_rows=18)
        for offset,record,count in ((0,ok,0),(1,ok,0),(2,ok,1),(0,dict(ok,account_id=2),1),
                                    (0,dict(ok,verified_rows=0),1),(0,dict(ok,verified_rows=21),1)):
            lines=[preview,event("17:00:0"+str(offset),record)]
            for order in (lines,lines[::-1]):
                self.assertEqual(log_issue_summary(order)["issue_groups"],count)
        self.assertEqual(log_issue_summary([preview])["issue_groups"],1)

    def test_identity_read_and_login_are_distinct_and_local_queue_is_quiet(self):
        dm=dict(task="dm_collect",platform="shipinhao",stage="finished",remote_stage="get-finder-username",
                http_status=400,remote_http=200,business_code=300342,state="upstream_error")
        busy=dict(task="interaction_collect",platform="douyin",interaction_phase="automation",
                  interaction_auto="guarded",douyin_auto_reason="account_guard",defer_reason="busy")
        events=[dm,dict(dm,state="login_required",business_code=300334),busy,
                dict(busy,douyin_auto_reason="preflight",defer_reason="cooldown")]
        report=log_issue_summary([event("17:00:0"+str(i),item) for i,item in enumerate(events)])
        self.assertEqual(report["issue_groups"],3)
        self.assertIn("检查登录状态",str(report))
        self.assertIn("登录已失效",str(report))
        self.assertIn("平台风险冷却",str(report))

    def test_repeated_unobservable_page_and_unrelated_http_failures_stay_separate(self):
        xhs={"task":"interaction_collect","stage":"finished","platform":"xhs","page_state":"no_notification_page","native_rows":0}
        comment={"component":"CreatorHub","operation":"作品评论接收","platform":"shipinhao","http_status":400}
        lines=[event("17:26:46",xhs),event("17:23:00",{**xhs,"page_state":"notification_list_empty"}),
               event("17:09:22",comment,"ERROR","failure"),event("16:49:58",comment,"ERROR","failure"),
               event("16:39:48",xhs),event("16:39:00",{"task":"dm_realtime","stage":"dispatch","platform":"xhs","state":"receiving"})]
        result=log_issue_summary(lines)
        self.assertEqual((result["scanned"],result["issue_groups"]),(6,2))
        first,second=result["issues"]
        self.assertEqual((first["platform"],first["reason"],first["count"]),("小红书","未看到通知页",2))
        self.assertEqual((first["first"],first["last"]),("2026-12-16 16:39:48","2026-12-16 17:26:46"))
        self.assertEqual((second["platform"],second["area"],second["reason"],second["count"]),("视频号","评论采集","HTTP 400",2))

    def test_task_and_matching_incident_count_once_without_copying_noisy_data(self):
        common={"incident":"aabbccddeeff","platform":"xhs","private":"my-token","customer":"my-customer","account_id":44}
        lines=[event("17:00:02",{**common,"task":"interaction_collect","stage":"failed","failure_code":"network_error"}),
               event("17:00:01",{**common,"http_status":403,"operation":"打开小红书通知页"},"ERROR","failure"),
               event("16:59:00",{"task":"interaction_collect","interaction_open":"verification","platform":"xhs"}),
               event("16:57:00",{"task":"comment_collect","stage":"deferred","defer_reason":"cooldown"})]
        result=log_issue_summary(lines,max_groups=1)
        self.assertEqual(result["issue_groups"],2)
        self.assertEqual(len(result["issues"]),1)
        self.assertEqual(result["issues"][0]["count"],1)
        self.assertEqual(result["issues"][0]["reason"],"HTTP 403")
        self.assertNotRegex(json.dumps(result,ensure_ascii=False),r"my-token|my-customer|aabbccddeeff|account_id")

    def test_malformed_or_spoofed_fields_cannot_break_or_leak_in_summary(self):
        lines=[event("17:00:02",{"platform":["xhs"],"operation":{"private":"secret"},"failure_code":["bad"],"state":"failed"},"ERROR"),
               "2026-12-16 17:00:00,000 INFO detail {",
               "normal"]
        result=log_issue_summary(lines)
        self.assertEqual(result["issue_groups"],1)
        self.assertEqual(result["issues"][0]["reason"],"其他异常（原因未分类）")
        self.assertNotIn("secret",json.dumps(result))


    def test_count_only_and_page_state_are_distinct_and_replays_do_not_inflate_the_summary(self):
        xhs={"task":"interaction_collect","platform":"xhs","account_id":5,"page_state":"no_notification_page",
             "last_response":1797470015}
        count={"platform":"douyin","account_id":6,"category":"unread_count","http_status":200,
               "schema_kind":"count_shape","observed_at":1797470020,"rows_count":None}
        lines=[event("09:50:00",{**xhs,"observation_origin":"historical_snapshot"}),
               event("09:50:00",{**count,"observation_origin":"historical_snapshot"},"INFO","interaction detail"),
               event("09:40:00",xhs),event("09:34:00",xhs),  # Legacy duplicate with different write time.
               event("09:32:00",count,"INFO","interaction detail"),
               event("09:31:00",{**count,"http_observation":"empty_list","schema_kind":"notice_list",
                                 "rows_count":0},"INFO","interaction detail"),
               event("09:29:00",{"task":"interaction_collect","interaction_phase":"persist","persisted_changes":2}),
               event("09:28:00",{"task":"work_sync","platform":"xhs","state":"completed",
                                 "traffic_reason":"creator_no_notes"})]
        result=log_issue_summary(lines)
        issues={r["reason"]:r["count"] for r in result["issues"]}
        self.assertEqual(issues,{"未看到通知页":1,"仅看到未读计数结构，未见通知明细":1,"创作者中心未返回作品数据":1})
        self.assertNotIn("account_id",json.dumps(result))

    def test_resident_evidence_distinguishes_navigation_read_and_persist_failures(self):
        base={"task":"interaction_collect","platform":"xhs","observation_origin":"current_observation"}
        lines=[event("11:00:00",{**base,"page_state":"no_notification_page","tabs_live":0}),
               event("11:01:00",{**base,"page_state":"no_notification_page","tabs_live":1,"tabs_auth_route":1}),
               event("11:02:00",{**base,"page_state":"notification_state_unavailable","page_eval_timeout":1}),
               event("11:03:00",{**base,"page_state":"notification_rows_seen","page_write_failed":1}),
               event("11:04:00",{**base,"page_state":"notification_list_empty","page_route_changed":1})]
        issues={r["reason"] for r in log_issue_summary(lines)["issues"]}
        self.assertEqual(issues,{"账号浏览器没有存活页面","只看到登录或验证相关页面，未看到通知页","通知页已打开，读取超时","已识别互动明细，但写入未确认"})

    def test_channels_adapter_and_missing_entry_are_separate_and_deduplicated(self):
        def startup(stamp,status):
            return event(stamp,{"patches":{"channels_comments":status}},"INFO","runtime detail")
        failure={"operation":"作品评论接收","platform":"shipinhao","http_status":400,"incident":"b586867eb465",
                 "message":"CreatorHub 拒绝请求：视频号网页未找到可见评论按钮，未能确认评论（不等于无评论）"}
        lines=[startup("11:28:34","skipped_unrecognized_source"),startup("11:29:00","applied"),
               startup("11:30:00","already_fixed"),startup("11:31:00",["secret"]),
               event("11:33:46",{"stage":"failed","task":"comment_collect","incident":failure["incident"]}),
               event("11:33:46",failure,"ERROR","failure"),startup("11:35:00","skipped_unrecognized_source"),
               event("11:35:01",{**failure,"incident":"111111111111","message":failure["message"]+" secret"},"ERROR","failure")]
        result=log_issue_summary(lines)
        self.assertNotIn("secret",str(result))
        self.assertEqual(result["issue_groups"],3)
        unknown,adapter,control=result["issues"]
        self.assertEqual(unknown["reason"],"HTTP 400")
        self.assertEqual((adapter["platform"],adapter["area"],adapter["count"]),("视频号","评论适配",2))
        self.assertEqual((adapter["first"],adapter["last"]),("2026-12-16 11:28:34","2026-12-16 11:35:00"))
        self.assertEqual((control["reason"],control["count"]),("HTTP 400 · 未找到评论入口",1))
