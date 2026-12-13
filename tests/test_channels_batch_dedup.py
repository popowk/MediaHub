"""Preserve verified video-channel messages across overlapping read batches."""
import time
import unittest

from mediahub import shipinhao_dm as dm
from mediahub import shipinhao_live as live


class ChannelsBatchDedupTests(unittest.TestCase):
    def setUp(self):
        self.now=int(time.time())-10
        self.row={"sessionId":"c","svrMsgId":"m","ts":self.now,
                  "fromUsername":"peer","toUsername":"self",
                  "textMsg":{"content":"你好"}}
        self.profiles={"c":{"username":"peer","nickname":"客户"}}

    def test_sparse_duplicate_does_not_erase_message_or_direction(self):
        sparse={"sessionId":"c","svrMsgId":"m","ts":self.now}
        for rows in ([self.row,sparse],[sparse,self.row]):
            with self.subTest(rows=rows):
                thread=dm.normalize(rows,self.profiles,"self")[0]
                self.assertEqual(thread["last_text"],"你好")
                self.assertEqual(len(thread["messages"]),1)
                msg=thread["messages"][0]
                self.assertEqual((msg["text"],msg["msg_type"],msg["direction"]),("你好","text","in"))

    def test_conflicting_identity_is_not_resurrected_by_third_copy(self):
        for changed in ({"ts":self.now+1},{"fromUsername":"self","toUsername":"peer"}):
            with self.subTest(changed=changed):
                conflict={**self.row,**changed}
                other={**self.row,"svrMsgId":"other"}
                threads=dm.normalize([self.row,conflict,self.row,other],self.profiles,"self")
                self.assertEqual([m["msg_id"] for m in threads[0]["messages"]],["other"])
                self.assertEqual(dm.normalize([self.row,conflict],self.profiles,"self"),[])

    def test_native_verified_nontext_keeps_real_id_without_inventing_greeting(self):
        row={k:v for k,v in self.row.items() if k!="textMsg"}
        threads=live.verified_threads({"msg":[row,row]},"self",self.profiles)
        msg=threads[0]["messages"][0]
        self.assertEqual((msg["msg_id"],msg["direction"],msg["msg_type"],msg["text"]),
                         ("m","in","nontext",""))
        self.assertEqual(len(threads[0]["messages"]),1)
        self.assertEqual(live.verified_threads({"msg":[{**row,"toUsername":"other"}]},"self",self.profiles),[])
