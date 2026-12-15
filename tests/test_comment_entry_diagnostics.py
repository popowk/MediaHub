import unittest
from mediahub.account_sync import failure_reason, work_failure_code
from mediahub.channels_comment_patch import CommentCapture

class DiagnosticReasonTest(unittest.TestCase):
    def test_reason_classification(self):
        for error,expected in [("missing_uid","missing_identity"),("logged_out","auth_required"),("empty_feed","empty_feed"),("timeout","timeout"),("random secret","unknown")]:
            self.assertEqual(work_failure_code(failure_reason({"error":error},"kuaishou")),expected)

    def test_comment_entry_reason(self):
        capture=CommentCapture("A")
        capture.entry_status="opened"
        self.assertEqual(capture.error(),"视频号已打开目标评论入口但未捕获评论响应")
        for status,expected in (
            ("ambiguous","视频号评论入口存在多个候选按钮"),
            ("no_control","视频号评论入口未找到可见评论按钮"),
            ("unscoped","视频号评论入口缺少明确作品标识"),
            ("identity_mismatch","视频号评论入口作品标识不匹配"),
            ("changed","视频号评论入口点击前已变化"),
            ("click_failed","视频号评论入口点击失败"),
            ("scan_incomplete","视频号评论入口扫描不完整"),
            ("missing","视频号评论入口未确认")):
            capture.entry_status=status
            self.assertEqual(capture.error(),expected)
