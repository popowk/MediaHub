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

class RecheckedCommentControlTest(unittest.TestCase):
    def test_comment_error_evidence_survives_fastapi_then_summary(self):
        import io,json
        from urllib.error import HTTPError
        from mediahub.catalog import upstream_error_reason
        from mediahub.logs import log_issue_summary
        c=CommentCapture("private_work_id")
        c.record_entry("no_control");c.management_rescanned=True
        reason=c.error()
        self.assertIn("滚动后",reason)
        self.assertNotIn("private_work_id",reason)
        error=HTTPError("http://localhost/",400,"Bad request",{},
                        io.BytesIO(json.dumps({"detail":"抓评论失败:"+reason+" (private contents)"},ensure_ascii=False).encode()))
        error.creatorhub_route="POST /api/account-works/22/comments/sync"
        safe=upstream_error_reason(error)
        self.assertIn("滚动后",safe)
        self.assertNotIn("private",safe)
        fault={"operation":"作品评论接收","platform":"shipinhao","http_status":400,
               "message":"CreatorHub 拒绝请求："+safe}
        summary=log_issue_summary(["2026-12-18 10:52:26,000 ERROR failure "+json.dumps(fault,ensure_ascii=False)])
        self.assertEqual(summary["issues"][0]["reason"],"HTTP 400 · 已到评论管理页，滚动后仍未找到入口")
        self.assertTrue(c.summary()["management_rescanned"])
        c.record_entry("ambiguous")
        self.assertNotIn("滚动后",c.error())


    def test_douyin_failure_code_is_exact_and_keeps_existing_cooldown_reason(self):
        import io,json
        from urllib.error import HTTPError
        from mediahub.catalog import upstream_error_reason
        from mediahub.xhs_stats_patch import DOUYIN_COMMENT_FAILURES
        generic="抖音作品页未收到可核实的评论列表，请检查登录和评论区加载情况"
        for code in (*DOUYIN_COMMENT_FAILURES,"decode_failed private note","other"):
            body=json.dumps({"detail":"抓评论失败:未拦截到评论("+code+")"}).encode()
            error=HTTPError("http://localhost/",400,"",{},io.BytesIO(body))
            error.creatorhub_route="POST /api/account-works/22/comments/sync"
            self.assertEqual(upstream_error_reason(error),generic)
            self.assertEqual(getattr(error,"creatorhub_comment_failure",None),
                             code if code in DOUYIN_COMMENT_FAILURES else None)

class LateCommentControlTest(unittest.IsolatedAsyncioTestCase):
    async def test_rescans_only_an_absent_control(self):
        from unittest.mock import AsyncMock, patch
        from mediahub.channels_comment_patch import open_scoped_entry_when_ready
        with patch("mediahub.channels_comment_patch.open_scoped_entry", new=AsyncMock(side_effect=["no_control", "opened"])) as scan, patch("mediahub.channels_comment_patch.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(await open_scoped_entry_when_ready(None, "A", None), "opened")
            self.assertEqual(scan.await_count, 2)
        with patch("mediahub.channels_comment_patch.open_scoped_entry", new=AsyncMock(return_value="ambiguous")) as scan:
            self.assertEqual(await open_scoped_entry_when_ready(None, "A", None), "ambiguous")
            self.assertEqual(scan.await_count, 1)

class MultiRouteDiagnosticTest(unittest.TestCase):
    def test_fallback_cannot_erase_ambiguity_or_report_empty(self):
        capture=CommentCapture("A")
        capture.record_entry("ambiguous")
        capture.record_entry("no_control")
        self.assertEqual(capture.entry_status,"ambiguous")
        self.assertIn("多个候选",capture.error())
        capture.record_entry("opened")
        capture.record_entry("no_control")
        self.assertEqual(capture.entry_status,"opened")
        self.assertIn("未捕获",capture.error())


class ManagementFrameTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def frame(indexes, url="https://channels.weixin.qq.com/child", size=1):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        candidate=SimpleNamespace(is_visible=AsyncMock(return_value=True),evaluate=AsyncMock(return_value=[0]))
        options=SimpleNamespace(count=AsyncMock(return_value=size),evaluate_all=AsyncMock(return_value=indexes),
                                nth=lambda index:candidate)
        return SimpleNamespace(url=url,locator=lambda selector:options),candidate

    async def test_management_requires_unique_option_across_trusted_frames(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from mediahub.channels_comment_patch import MANAGEMENT_ROUTE,open_management_work
        main,_=self.frame([],MANAGEMENT_ROUTE)
        child,option=self.frame([0])
        unrelated,_=self.frame([0],"https://other.example/child")
        page=SimpleNamespace(url=MANAGEMENT_ROUTE,frames=[main,child,unrelated])
        click=AsyncMock()
        self.assertEqual(await open_management_work(page,"A",click),"opened")
        click.assert_awaited_once_with(option,page=page,timeout=2500)
        click.reset_mock()
        other,_=self.frame([0])
        page.frames=[main,child,other]
        self.assertEqual(await open_management_work(page,"A",click),"ambiguous")
        page.frames=[main,unrelated]
        self.assertEqual(await open_management_work(page,"A",click),"no_control")
        page.frames=[main,self.frame([0],size=801)[0]]
        self.assertEqual(await open_management_work(page,"A",click),"scan_incomplete")
        page.frames=[main]*13
        self.assertEqual(await open_management_work(page,"A",click),"scan_incomplete")
        page.frames=[main,child]
        child.locator("").evaluate_all.side_effect=[[0],[]]
        self.assertEqual(await open_management_work(page,"A",click),"changed")
        click.assert_not_awaited()

class ManagementRecheckTest(unittest.IsolatedAsyncioTestCase):
    async def test_bound_and_stop_states(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from mediahub.channels_comment_patch import MANAGEMENT_ROUTE
        page=SimpleNamespace(url=MANAGEMENT_ROUTE)
        c=CommentCapture("private");c.entry_status="no_control"
        with patch("mediahub.channels_comment_patch.open_comment_work_when_ready",new=AsyncMock(return_value="no_control")) as lookup:
            for expected in (True,True,False):
                self.assertEqual(await c.recheck_management_entry(page,"private",None),expected)
            self.assertEqual(lookup.await_count,2)
            self.assertEqual(c.summary()["management_rescans"],2)
        for stop in ("ambiguous","changed","click_failed","scan_incomplete","opened"):
            c=CommentCapture("private");c.entry_status=stop
            self.assertFalse(await c.recheck_management_entry(page,"private",None))
        for restriction in ("restricted","verified","left_page"):
            c=CommentCapture("private");c.entry_status="no_control"
            if restriction=="restricted": c.hard_error="risk_http"
            if restriction=="verified": c.verified=1
            if restriction=="left_page": page=SimpleNamespace(url="https://example.org")
            self.assertFalse(await c.recheck_management_entry(page,"private",None))

    async def test_unscoped_entry_rechecks_after_late_canonical_index(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock,patch
        from mediahub.channels_comment_patch import MANAGEMENT_ROUTE
        c=CommentCapture("A")
        c.record_entry("unscoped")
        c.record_management_options(1,0)
        page=SimpleNamespace(url=MANAGEMENT_ROUTE)
        post="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/post/post_list"
        with patch("mediahub.channels_comment_patch.open_comment_work_when_ready",new=AsyncMock(return_value="opened")) as lookup:
            lookup.side_effect=["unscoped","opened"]
            self.assertTrue(await c.recheck_management_entry(page,"A",None))
            lookup.assert_awaited_once_with(page,"A",None,c,immediate=True)
            self.assertEqual(c.entry_status,"unscoped")
            lookup.reset_mock()
            c.ingest(post,200,None,{"data":{"list":[{"objectId":"A"}]}})
            self.assertTrue(c.indexed_target())
            self.assertFalse(c.preview() or c.entry_aliases())
            self.assertTrue(await c.recheck_management_entry(page,"A",None))
            lookup.assert_awaited_once_with(page,"A",None,c)
            self.assertFalse(await c.recheck_management_entry(page,"A",None))
        self.assertEqual(c.verified,0)
        self.assertIn("未捕获评论响应",c.error())

    def test_management_scroll_stop_explains_exit_without_urls(self):
        from types import SimpleNamespace
        from mediahub.channels_comment_patch import MANAGEMENT_ROUTE
        c=CommentCapture("private")
        self.assertEqual(c.summary()["management_scroll_stop"],"not_observed")
        p=SimpleNamespace(url=MANAGEMENT_ROUTE+"?objectId=private")
        for n,reason in [(0,"scroll_budget"),(2,"no_new_rows")]:
            c.finish_management_scroll(p,n)
            self.assertEqual(c.summary()["management_scroll_stop"],reason)
        p.url="https://channels.weixin.qq.com/other?private"
        c.finish_management_scroll(p,0)
        self.assertEqual(c.summary()["management_scroll_stop"],"route_changed")
        self.assertNotIn("private",str(c.summary()))

    async def test_complete_trusted_observation_to_export(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from urllib.error import HTTPError
        from mediahub.channels_comment_patch import open_management_work, MANAGEMENT_ROUTE
        from mediahub.catalog import upstream_error_reason
        from mediahub.logs import log_issue_summary
        import io,json
        for count,expected in ((0,"管理页未识别到作品选项或评论按钮"),(4,"管理页有作品候选，未确认目标评论入口")):
            main=ManagementFrameTest.frame([],MANAGEMENT_ROUTE,size=count)[0]
            other=ManagementFrameTest.frame([0],"https://unrelated.example",size=88)[0]
            c=CommentCapture("private");c.entry_status="no_control";c.management_rescanned=True
            page=SimpleNamespace(url=MANAGEMENT_ROUTE,frames=[main,other])
            self.assertEqual(await open_management_work(page,"private",AsyncMock(),c),"no_control")
            self.assertEqual(c.summary()["option_peak"],count)
            self.assertEqual(c.summary()["trusted_frame_peak"],1)
            self.assertNotIn("private",str(c.summary()))
            e=HTTPError("http://localhost",400,"",{},io.BytesIO(json.dumps({"detail":"抓评论失败:"+c.error()+" secret"}).encode()))
            e.creatorhub_route="POST /api/account-works/999/comments/sync"
            safe=upstream_error_reason(e);self.assertNotIn("secret",safe)
            fault={"operation":"作品评论接收","platform":"shipinhao","http_status":400,"message":"CreatorHub 拒绝请求："+safe}
            issues=log_issue_summary(["2026-12-18 10:52:26,000 ERROR failure "+json.dumps(fault,ensure_ascii=False)])["issues"]
            self.assertEqual(issues[0]["reason"],"HTTP 400 · "+expected)
