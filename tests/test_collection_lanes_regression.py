"""Keep the four MediaHub collection lanes independent when replayed together."""
import json
import unittest

from mediahub.logs import log_issue_summary


def sample(index, payload, kind="detail"):
    return f"2026-12-17 14:16:{index:02},000 INFO {kind} " + json.dumps(payload)


class CollectionLanesRegression(unittest.TestCase):
    def test_work_sync_success_and_private_poll_do_not_mask_native_interaction_failures(self):
        base = {"stage": "finished", "account_id": 5}
        observations = [
            sample(1, {**base, "task": "work_sync", "platform": "xhs", "state": "completed",
                       "fetched": 170, "traffic_reason": "creator_no_notes"}),
            sample(2, {**base, "task": "interaction_collect", "platform": "xhs",
                       "page_state": "no_notification_page", "tabs_live": 1, "tabs_other_xhs": 1}),
            sample(3, {**base, "task": "dm_realtime", "platform": "xhs",
                       "native_phase": "signal", "native_reason": "websocket_message"}),
            sample(4, {**base, "task": "dm_realtime", "platform": "xhs",
                       "native_phase": "no_new_messages", "native_trigger": "push"}),
            sample(5, {"platform": "douyin", "account_id": 4, "category": "unread_count",
                       "http_status": 200, "schema_kind": "count_shape"}, "interaction detail"),
            sample(6, {"platform": "douyin", "account_id": 4, "task": "comment_collect",
                       "state": "collected", "added": 1}),
        ]
        result = log_issue_summary(observations)
        groups = {(row["platform"], row["area"]): row["count"] for row in result["issues"]}
        self.assertEqual(groups, {("小红书", "作品同步"): 1, ("小红书", "互动通知"): 1,
                                  ("抖音", "互动通知"): 1})
        self.assertEqual(result["issue_groups"], 3)
        self.assertNotIn("account_id", json.dumps(result))

    def test_distinguish_observed_failures_from_configured_and_healthy_lanes(self):
        stamp = "2026-12-18 10:{}.{:03d} INFO {} "
        events = [
            (8, 41, "detail", {"platform":"xhs","task":"interaction_collect","interaction_phase":"automation",
               "interaction_auto":"unsupported","xhs_auto_reason":"service_worker_scope_match"}),
            (12, 15, "failure", {"platform":"shipinhao","operation":"作品评论接收","http_status":400,
               "message":"CreatorHub 拒绝请求：视频号网页未找到可见评论按钮，未能确认评论（不等于无评论）"}),
            (22, 20, "interaction detail", {"platform":"douyin","category":"unread_count","schema_kind":"count_shape",
               "http_status":200,"count_fields":{"interactive_group":["array"]},"detail_request":"not_observed"}),
            (48, 7, "detail", {"platform":"kuaishou","task":"work_sync","state":"failed","failure_code":"empty_feed"}),
            (56, 38, "detail", {"platform":"xhs","task":"work_sync","state":"completed","fetched":171,
               "traffic_reason":"creator_no_notes","traffic_detail_http":406,"traffic_detail_status":"http_error","traffic_list_status":"absent"}),
            (56, 40, "detail", {"platform":"xhs","task":"interaction_collect","interaction_phase":"page",
               "page_state":"no_notification_page","xhs_auto_enabled":True,"tabs_other_xhs":1}),
            (57, 10, "detail", {"platform":"douyin","task":"comment_collect","state":"collected","added":1}),
        ]
        lines = [stamp.format(f"{minute:02d}:{second:02d}",0,prefix)+json.dumps(payload)
                 for minute,second,prefix,payload in reversed(events)]
        result = log_issue_summary(lines)
        self.assertCountEqual(
            [(row["platform"],row["area"],row["count"]) for row in result["issues"]],
            [("小红书","互动通知",1),("视频号","评论采集",1),("抖音","互动通知",1),
             ("快手","作品同步",1),("小红书","作品同步",1)],
        )
