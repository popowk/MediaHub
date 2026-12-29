import unittest
from mediahub.channels_comment_patch import CommentCapture

URL="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/comment/list"

class ChannelsCommentScopeTest(unittest.TestCase):
    def test_only_one_broken_authenticated_video_list_may_reopen(self):
        from types import SimpleNamespace
        video="https://channels.weixin.qq.com/platform/post/list"
        class Request:
            url=URL.replace("comment/list","post/post_list")
            failure="net::ERR_ABORTED"
        def capture(failure=Request.failure):
            cap=CommentCapture("A")
            cap.enter_route(video)
            cap.record_entry("unscoped")
            cap.auth_results["ok"]=1
            req=Request()
            req.failure=failure
            cap.post_requested(req)
            cap.post_failed(req)
            return cap
        page=SimpleNamespace(url=video)
        self.assertTrue(capture()._can_reopen_video(page,video))
        self.assertFalse(capture("net::ERR_BLOCKED_BY_CLIENT")._can_reopen_video(page,video))
        self.assertFalse(capture()._can_reopen_video(SimpleNamespace(url=video+"?other"),video))
        for attr,value in (("overflow",True),("hard_error","risk_http"),("seen",1),("post_reloads",1),
                           ("auth_results",{"rejected":1}),("post_responses",1),("entry_status","ambiguous")):
            cap=capture()
            setattr(cap,attr,value)
            self.assertFalse(cap._can_reopen_video(page,video),attr)

    def test_201_requires_success_and_independent_work_identity(self):
        post=URL.replace("comment/list","post/post_list")
        for code in ({},{"errCode":-1},{"errCode":0,"success":False},{"ret":False},
                     {"errCode":0,"baseResponse":{"ret":1}},{"code":"unknown"}):
            cap=CommentCapture("target")
            cap.ingest(post,201,None,dict(code,data={"list":[{"objectId":"target"}]}))
            cap.ingest(URL,201,'{"objectId":"target"}',dict(code,data={"list":[{"commentId":"1"}]}))
            self.assertFalse(cap.indexed_target() or cap.verified or cap.rows,code)
        cap=CommentCapture("target")
        cap.ingest(post,201,None,{"errCode":0,"data":{"list":[{"objectId":"target"}]}})
        self.assertTrue(cap.indexed_target())
        self.assertFalse(cap.verified)
        cap.ingest(URL,201,'{"objectId":"other"}',{"errCode":0,"data":{"list":[{"commentId":"1"}]}})
        cap.ingest(URL,201,'{"objectId":"target"}',{"errCode":0,"data":{"errCode":-1,"list":[]}})
        cap.ingest(URL,201,'{"objectId":"target"}',{"errCode":0,"data":{"list":[{"objectId":"other","commentId":"2"}]}})
        self.assertFalse(cap.verified or cap.rows)
        cap.ingest(URL,201,'{"exportId":"target"}',{"baseResponse":{"ret":0},"data":{"list":[]}})
        self.assertEqual(cap.verified,1)
        self.assertNotIn("target",str(cap.summary()))

    def test_post_result_diagnostics_and_native_wait(self):
        post=URL.replace("comment/list","post/post_list")
        stats=post.replace("/post/","/statistic/")
        for endpoint,status,payload,kind,busy in (
                (post,200,{"errCode":0,"data":{"list":[]}},"empty",True),
                (post,201,{"errCode":0,"data":{"totalCount":0}},"unknown_shape",True),
                (post,201,None,"invalid",True),(post,204,None,"http_error",True),
                (post,201,{"data":{"list":[]}},"unknown",True),
                (post,201,{"errCode":1,"data":{}},"rejected",True),
                (post,201,{"errCode":0,"data":{"totalCount":5}},"unknown_shape",False),
                (stats,201,{"errCode":0,"data":{"list":[]}},"empty",False)):
            cap=CommentCapture("secret")
            cap.enter_route("https://channels.weixin.qq.com/platform/post/list")
            req=type("Request",(),{"url":endpoint+"?private=secret"})()
            cap.post_requested(req)
            self.assertTrue(cap.post_busy())
            result=cap.ingest(req.url,status,None,payload)
            cap.response_read(req,result)
            self.assertEqual(cap.post_busy(),busy)
            self.assertEqual(cap.summary()["post_results"],{kind:1})
            self.assertNotIn("secret",str(cap.summary()))
            self.assertFalse(cap.verified or cap.rows)
        cap.ingest(post.replace("post/post_list","auth/auth_data"),201,None,{"errCode":-1})
        self.assertTrue(cap.post_busy())

    def test_export_only_index_matches_exact_stored_id_until_conflict(self):
        probe=CommentCapture("E")
        probe.index_posts(200,{"list":[{"exportId":"E"}]})
        self.assertTrue(probe.indexed_target())
        self.assertEqual(probe.entry_aliases(),[])
        probe.ingest(URL,200,'{"exportId":"E"}',{"data":{"list":[{"commentId":"1"}]}})
        self.assertEqual(probe.verified,1)
        probe.index_posts(200,{"list":[{"objectId":"B","exportId":"E"}]})
        probe.ingest(URL,200,'{"exportId":"E"}',{"data":{"list":[]}})
        self.assertFalse(probe.rows or probe.verified)
        self.assertTrue(probe.hard_error)
        self.assertFalse(probe.indexed_target())
        probe.index_posts(200,{"list":[{"exportId":"E"}]})
        self.assertFalse(probe.indexed_target())

    def test_finder_ids_cannot_inherit_conflicting_request_or_parent_scope(self):
        for field in ("finderExportId","finder_export_id","finderObjectId","finder_object_id"):
            probe=CommentCapture("A")
            probe.index_posts(200,{"list":[{"objectId":"B","exportId":"EB"}]})
            wrong={"commentId":"2",field:"EB"}
            probe.ingest(URL+"?objectId=A",200,None,{"list":[wrong,{"commentId":"1","replyList":[wrong]}]})
            self.assertEqual(probe.rows,{"1":{"commentId":"1","replyList":[]}})
            probe.ingest(URL+"?objectId=A&"+field+"=EB",200,None,{"list":[{"commentId":"3"}]})
            self.assertNotIn("3",probe.rows)

    def test_unscoped_empty_invalid_and_rejected_are_not_success(self):
        for status,body,payload,expected in [
            (200,None,{"data":{"list":[]}},"视频号评论作品归属未确认"),
            (200,'{"objectId":"A"}',{"data":{}},"视频号评论响应结构异常"),
            (200,'{"objectId":"A"}',{"errCode":1,"data":{"list":[]}},"视频号评论接口返回失败"),
            (200,'{"objectId":"A"}',None,"视频号评论响应结构异常"),
        ]:
            capture=CommentCapture("A")
            capture.ingest(URL,status,body,payload)
            self.assertEqual(capture.error(),expected)
            self.assertEqual(capture.verified,0)

    def test_post_index_cannot_verify_comments_or_leak_preview(self):
        post=URL.replace("comment/list","post/post_list")
        cover="https://example.invalid/cover?private=secret"
        row={"objectId":"A","objectDesc":{"description":"test   title","media":[{"coverUrl":cover}]}}
        payload={"data":{"objectList":[row]}}
        cap=CommentCapture("A")
        cap.ingest(post.replace("channels.","other."),200,None,payload)
        cap.ingest(post,200,None,dict(payload,errCode=1))
        self.assertIsNone(cap.preview())
        cap.ingest(post,200,None,payload)
        self.assertEqual(cap.preview(),[cover,"test title"])
        cap.ingest(URL,200,None,{"data":{"list":[{"commentId":"c"}]}})
        self.assertFalse(cap.verified or cap.rows)
        for token in ("secret","title"):
            self.assertNotIn(token,str(cap.summary()))
        cap.ingest(post,200,None,{"data":{"list":[dict(row,objectId="B")]}})
        self.assertIsNone(cap.preview())
        cap.ingest(post,403,None,payload)
        self.assertTrue(cap.hard_error)

    def test_short_title_and_thumbnail_are_scoped_and_never_verify_comments(self):
        cap=CommentCapture("A")
        post=URL.replace("comment/list","post/post_list")
        thumb="https://example.invalid/thumb?private=secret"
        row={"object_id":"A","export_id":"E","desc":{"description":"full","shortTitle":"short",
             "media":[{"coverUrl":"https://example.invalid/cover","thumbUrl":thumb}]}}
        cap.ingest(post.replace("/post/post_list","/statistic/post_list"),200,None,{"data":{"list":[row]}})
        self.assertEqual(cap.entry_aliases(),["E"])
        self.assertEqual(len(cap.previews()),4)
        self.assertIn([thumb,"short"],cap.previews())
        cap.ingest(post,200,None,{"data":{"list":[{"objectId":"B","title":"short","coverUrl":thumb}]}})
        self.assertNotIn([thumb,"short"],cap.previews())
        self.assertIn([thumb,"full"],cap.previews())
        self.assertNotIn("secret",str(cap.summary()))
        self.assertFalse(cap.verified)
        cap.ingest(post,200,None,{"data":{"list":[dict(row,objectId="B")]}})
        self.assertFalse(cap.previews() or cap.entry_aliases())

    def test_alternate_entry_id_expires_on_conflict_and_is_not_a_receipt(self):
        post=URL.replace("comment/list","post/post_list")
        cap=CommentCapture("A")
        for owner,aliases in (("A",["alternate"]),("B",[])):
            cap.ingest(post,200,None,{"data":{"list":[{"objectId":owner,"exportId":"alternate"}]}})
            self.assertEqual(cap.entry_aliases(),aliases)
            cap.ingest(URL,200,'{"exportId":"alternate"}',{"data":{"list":[]}})
            self.assertFalse(cap.verified)
            self.assertNotIn("alternate",str(cap.summary()))

    def test_scoped_valid_empty_and_replies(self):
        capture=CommentCapture("A")
        capture.ingest(URL,200,'{"objectId":"A"}',{"errCode":0,"data":{"list":[]}})
        self.assertEqual(capture.error(),"")
        self.assertEqual(capture.verified,1)
        capture.ingest(URL,200,'{"objectId":"A"}',{"data":{"list":[
            {"commentId":"1","objectId":"A","replyList":[{"commentId":"2"},
                {"commentId":"3","objectId":"B"}]},
            {"commentId":"4","objectId":"B"}]}})
        self.assertEqual(set(capture.rows),{"1"})
        self.assertEqual(capture.rows["1"]["replyList"],[{"commentId":"2"}])

    def test_unscoped_request_accepts_only_explicitly_matched_rows(self):
        capture=CommentCapture("A")
        capture.ingest(URL,200,None,{"data":{"list":[
            {"commentId":"1"},{"commentId":"2","objectId":"A"},{"commentId":"3","objectId":"B"}]}})
        self.assertEqual(set(capture.rows),{"2"})
        capture.ingest(URL,200,'{"objectId":"B"}',{"data":{"list":[{"commentId":"5","objectId":"A"}]}})
        self.assertEqual(set(capture.rows),{"2"})

    def test_restricted_response_is_not_empty(self):
        capture=CommentCapture("A")
        capture.ingest(URL,429,None,None)
        self.assertTrue(capture.error().startswith("risk_http:"))
        self.assertTrue(capture.hard_error)
        capture.ingest("https://example.com/mmfinderassistant-bin/comment/list",200,
                       '{"objectId":"A"}',{"data":{"list":[]}})
        self.assertEqual(capture.seen,1)
        self.assertNotIn("A",str(capture.summary()))
