import unittest
from mediahub.channels_comment_patch import CommentCapture

URL="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/comment/list"

class ChannelsCommentScopeTest(unittest.TestCase):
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
