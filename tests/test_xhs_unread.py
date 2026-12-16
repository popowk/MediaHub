import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from mediahub.xhs_unread import unread_counts,apply_native_unread


class NativeUnreadTest(unittest.TestCase):
    def test_only_explicit_counts(self):
        self.assertEqual(unread_counts({"data":{"unread_map":{"a":2,"b":{"count":0},"c":True,"d":-1,"e":"3"}}}),{"a":2,"b":0,"e":3})
        self.assertEqual(unread_counts({"success":False,"data":{"a":2}}),{})
        self.assertEqual(unread_counts({"data":None}),{})
        self.assertEqual(unread_counts({"data":{"a":{"unread_count":"0"},"b":"100001","c":"1.5","d":1.5,"e":"+1","f":"１２"}}),{"a":0})

    def test_count_change_publishes_without_synthetic_message(self):
        row=SimpleNamespace(id=1,conv_id="conversation",peer_uid="peer",unread_count=0)
        db=Mock()
        db.exec.return_value.all.return_value=[row]
        col=MagicMock()
        model=SimpleNamespace(account_id=col,platform=col,peer_uid=col,conv_id=col)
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


    def test_native_unread_queries_are_scoped_batched_and_alias_safe(self):
        # Use an explicit fake SQL expression to verify both IN predicates,
        # full-map conflict handling, and single transaction across batches.
        class Column:
            def __init__(self,name):
                self.name=name
            def __eq__(self,value):
                return (self.name,"eq",value)
            def in_(self,values):
                return Predicate(self.name,tuple(values))
        class Predicate:
            def __init__(self,name,values):
                self.name=name
                self.values=values
            def __or__(self,other):
                return (self,other)
        model=SimpleNamespace(**{k:Column(k) for k in ("account_id","platform","peer_uid","conv_id")})
        row=SimpleNamespace(id=1,conv_id="alias",peer_uid="peer",unread_count=0)
        conflict=SimpleNamespace(id=2,conv_id="conflict_alias",peer_uid="conflict_peer",unread_count=9)
        unrelated=SimpleNamespace(id=3,conv_id="unrelated",peer_uid="unrelated_peer",unread_count=7)
        counts={"peer":3,"conflict_peer":2,**{f"k{i}":0 for i in range(198)},"alias":3,"conflict_alias":0}
        queries=[]
        class Query:
            def where(self,*conditions):
                self.conditions=conditions
                return self
        def execute(query):
            queries.append(query.conditions)
            left,right=query.conditions[2]
            return SimpleNamespace(all=lambda:[r for r in (row,conflict,unrelated)
                if r.peer_uid in left.values or r.conv_id in right.values])
        db=Mock()
        db.exec.side_effect=execute
        receiver=Mock()
        modules={"app":SimpleNamespace(runtime=SimpleNamespace(im_receiver=receiver)),
                 "app.db":SimpleNamespace(get_session=lambda:nullcontext(db)),
                 "app.models":SimpleNamespace(DmConversation=model),
                 "sqlmodel":SimpleNamespace(select=lambda _:Query())}
        with patch.dict(sys.modules,modules):
            self.assertTrue(apply_native_unread(7,counts,{}))
            self.assertFalse(apply_native_unread(7,{},counts))
        self.assertEqual(len(queries),2)
        for query in queries:
            self.assertEqual(query[:2],(("account_id","eq",7),("platform","eq","xhs")))
            self.assertEqual(query[2][0].name,"peer_uid")
            self.assertEqual(query[2][1].name,"conv_id")
            self.assertEqual(query[2][0].values,query[2][1].values)
        self.assertEqual([len(q[2][0].values) for q in queries],[200,2])
        self.assertEqual((row.unread_count,conflict.unread_count,unrelated.unread_count),(3,9,7))
        db.add.assert_called_once_with(row)
        db.commit.assert_called_once_with()
        receiver.publish.assert_called_once_with(7,{"type":"unread","account_id":7,"conv_id":"alias","unread_count":3})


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

class NativeChatUnreadEdgeTest(unittest.TestCase):
    def test_stale_or_absent_frontier_still_wakes_exactly_once(self):
        from mediahub.xhs_unread import native_chat_unread_edge
        cache={}
        self.assertFalse(native_chat_unread_edge(cache,[{"chat_id":"A","unread_count":0,"max_store_id":7}]))
        self.assertTrue(native_chat_unread_edge(cache,[{"chat_id":"A","unread_count":"1","max_store_id":7}]))
        self.assertFalse(native_chat_unread_edge(cache,[{"chat_id":"A","unread_count":1}]))
        self.assertFalse(native_chat_unread_edge(cache,[{"chat_id":"A","max_store_id":7}]))
        self.assertFalse(native_chat_unread_edge(cache,[]))
        self.assertFalse(native_chat_unread_edge(cache,[{"chat_id":"A","unread_count":1}]))
        self.assertFalse(native_chat_unread_edge(cache,[{"chat_id":"A","unread_count":0}]))
        self.assertTrue(native_chat_unread_edge(cache,[{"chat_id":"A","unread_count":1}]))

    def test_rejects_ambiguous_invalid_group_and_identityless_counts(self):
        from mediahub.xhs_unread import native_chat_unread_edge
        cache={}
        self.assertFalse(native_chat_unread_edge(cache,[
            {"chat_id":"A","unread_count":1},{"chat_id":"A","unread_count":2},
            {"unread_count":5},{"chat_id":"B","unread_count":True},
            {"chat_id":"G","unread_count":1,"is_group_chat":True},
        ]))
        self.assertEqual(cache["native_chat_unread"],{})
