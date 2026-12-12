import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from mediahub.xhs_unread import unread_counts,apply_native_unread


class NativeUnreadTest(unittest.TestCase):
    def test_only_explicit_counts(self):
        self.assertEqual(unread_counts({"data":{"unread_map":{"a":2,"b":{"count":0},"c":True,"d":-1,"e":"3"}}}),{"a":2,"b":0,"e":3})
        self.assertEqual(unread_counts({"success":False,"data":{"a":2}}),{})
        self.assertEqual(unread_counts({"data":None}),{})
        self.assertEqual(unread_counts({"data":{"a":{"unread_count":"0"},"b":"100001","c":"1.5","d":1.5,"e":"+1","f":"１２"}}),{"a":0})

    def test_count_change_publishes_without_synthetic_message(self):
        row=SimpleNamespace(conv_id="conversation",peer_uid="peer",unread_count=0)
        db=Mock()
        db.exec.return_value.all.return_value=[row]
        col=Mock()
        model=SimpleNamespace(account_id=col,platform=col)
        receiver=Mock()
        query=Mock()
        query.where.return_value=query
        modules={"app":SimpleNamespace(runtime=SimpleNamespace(im_receiver=receiver)),
                 "app.db":SimpleNamespace(get_session=lambda:nullcontext(db)),
                 "app.models":SimpleNamespace(DmConversation=model),
                 "sqlmodel":SimpleNamespace(select=lambda _:query)}
        with patch.dict(sys.modules,modules):
            self.assertTrue(apply_native_unread(7,{"peer":2},{}))
            self.assertEqual(row.unread_count,2)
            db.commit.assert_called_once_with()
            receiver.publish.assert_called_once_with(7,{"type":"unread","account_id":7,"conv_id":"conversation","unread_count":2})
            self.assertFalse(apply_native_unread(7,{"peer":2},{"peer":2}))
            self.assertEqual(receiver.publish.call_count,1)
            row.unread_count=0  # Stale periodic snapshot must not suppress native correction.
            self.assertFalse(apply_native_unread(7,{"peer":2},{"peer":2}))
            self.assertEqual(row.unread_count,2)
            self.assertEqual(receiver.publish.call_count,2)
            self.assertFalse(apply_native_unread(7,{"peer":0},{"peer":2}))
            self.assertEqual(row.unread_count,0)
            self.assertEqual(receiver.publish.call_count,3)


    def test_missing_and_conflicting_counts_are_not_zero(self):
        from mediahub.xhs_unread import conversation_unread
        self.assertEqual(conversation_unread({"unread_count":0},{"peer":3},"peer","conv"),3)
        self.assertEqual(conversation_unread({"unread_count":5},{"peer":0},"peer","conv"),0)
        self.assertIsNone(conversation_unread({},{},"peer","conv"))
        self.assertIsNone(conversation_unread({"unread_count":2},{"peer":3,"conv":0},"peer","conv"))
        self.assertEqual(conversation_unread({"unread_count":"4"},{},"peer","conv"),4)


class PartialHistoryTest(__import__("unittest").TestCase):
    def test_verified_partial_history(self):
        from mediahub.xhs_realtime_patch import verified_partial_history
        valid={"store_id":102,"server_msg_id":"m102","create_time":1700000000,
               "sender_uid":"peer","receiver_uid":"self","direction":"in","group_chat":False}
        variants=[valid]+[{**valid,**change} for change in (
            {"store_id":100},{"store_id":105},{"store_id":True},
            {"server_msg_id":""},{"server_msg_id":"last:c"},{"server_msg_id":"ws:fake"},
            {"direction":"unknown"},{"direction":"out"},{"sender_uid":"other"},
            {"receiver_uid":"other"},{"group_chat":True},{"create_time":0})]
        assert verified_partial_history(variants,100,105,"peer","self")==[valid]
        assert verified_partial_history(variants,100,105,"peer","")==[]
        assert verified_partial_history(variants,100,105,"peer","peer")==[]
