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
