import asyncio
from contextlib import closing
import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, patch

from mediahub import interaction_probe as probe


class Page:
    def __init__(self,url):
        self.url=url
        self.handlers={}
    def on(self,event,handler):
        self.handlers[event]=handler
    def remove_listener(self,event,handler):
        if self.handlers.get(event) is handler:
            self.handlers.pop(event)
    def is_closed(self):
        return False


class XhsResidentNotificationTest(unittest.IsolatedAsyncioTestCase):
    async def test_existing_explore_socket_only_wakes_after_notification_navigation(self):
        page=Page("https://www.xiaohongshu.com/explore")
        socket=Page("wss://www.xiaohongshu.com/socket")
        observer=probe.ResidentSignal("unused",lambda:True)
        observer.attach_page(page)
        page.handlers["websocket"](socket)
        callback=socket.handlers["framereceived"]
        with patch.object(probe,"capture_enabled",return_value=True):
            callback(object())
            self.assertFalse(observer.event.is_set())
            page.url="https://www.xiaohongshu.com/notification"
            callback(object())
            self.assertTrue(observer.event.is_set())
            self.assertEqual(observer.signals,1)
            observer.event.clear()
            page.url="https://www.xiaohongshu.com/explore"
            callback(object())
            self.assertFalse(observer.event.is_set())
        observer.close()
        self.assertEqual(socket.handlers,{})

    async def test_resident_nonempty_rejected_rows_are_not_reported_as_empty(self):
        page=Page("https://www.xiaohongshu.com/notification")
        class Context:
            pages=[page]
        for group,expected in [
            ({"messageList":[{"time":int(time.time())}]},("notification_list_unverified",0)),
            ({"messageList":[],"rowCount":2},("notification_list_unverified",0)),
            ({"messageList":[],"rowCount":0},("notification_list_empty",0)),
        ]:
            page.evaluate=AsyncMock(return_value={"likes":group})
            with patch.object(probe,"capture_enabled",return_value=True),patch.object(probe,"save_observation") as save:
                self.assertEqual(await probe.sample_resident(Context(),"unused",5,lambda:True,{}),expected)
                save.assert_not_called()

    async def test_scoped_source_hint_prefers_supported_evidence_and_ignores_stale_or_inactive(self):
        original=sqlite3.connect
        uri="file:xhs_resident_test?mode=memory&cache=shared"
        patch_connect=lambda *args,**kwargs:original(uri,uri=True)
        accounts=[{"platform":"xhs","id":5,"status":"active"},{"platform":"xhs","id":6,"status":"active"},
                  {"platform":"xhs","id":9,"status":"inactive"}]
        with closing(original(uri,uri=True)) as keeper,patch.object(probe.sqlite3,"connect",side_effect=patch_connect),patch("mediahub.catalog.accounts",return_value=accounts):
            target=probe.InteractionProbe("unused")
            with keeper:
                keeper.execute("UPDATE interaction_config SET enabled=1 WHERE id=1")
                now=int(time.time())
                keeper.executemany("INSERT INTO interaction_resident_status (account_id,page_state,wake_reason,page_rows,socket_signals,sockets_observed,stamp) VALUES(?,?,?,?,?,?,?)",[
                    (5,"notification_list_unverified","poll",0,0,0,now),
                    (6,"notification_rows_seen","poll",3,0,0,now-360),
                    (9,"notification_rows_seen","poll",4,0,0,now),
                ])
            self.assertEqual(target.list(None,"xhs")["source_status"],[{"platform":"xhs","state":"resident_list_unverified"}])
            self.assertEqual(target.list(None,"xhs","5")["source_status"],[{"platform":"xhs","state":"resident_list_unverified"}])
            self.assertEqual(target.list(None,"xhs","6")["source_status"],[{"platform":"xhs","state":"not_observed"}])
            self.assertEqual(target.list(None,"xhs","9")["source_status"],[])
        self.assertEqual(probe.xhs_resident_source_state("off",["notification_rows_seen"]),"off")
        self.assertEqual(probe.xhs_resident_source_state("list_seen",["notification_list_empty"]),"list_seen")

    async def test_explore_to_notification_retries_immediately_but_discards_obsolete_snapshot(self):
        page=Page("https://www.xiaohongshu.com/explore")
        class Context:
            pages=[page]
        async def switch(_):
            page.url="https://www.xiaohongshu.com/notification?never_log_me=1"
            return {"sampleKind":"explore","counts":{"likes":99}}
        async def new_state(_):
            return {"sampleKind":"notification","likes":{"messageList":[]},"counts":{"likes":1}}
        async def evaluate(script):
            callback=next(callbacks)
            return await callback(script)
        callbacks=iter([switch,new_state])
        page.evaluate=AsyncMock(side_effect=evaluate)
        evidence={}
        with patch.object(probe,"capture_enabled",return_value=True),patch.object(probe,"save_unread",return_value=True) as unread:
            self.assertEqual(await probe.sample_resident(Context(),"unused",5,lambda:True,{},evidence),("notification_list_empty",0))
            unread.assert_called_once_with("unused",5,{"likes":1})
        self.assertEqual(page.evaluate.await_count,2)
        self.assertEqual(evidence["page_route_changed"],1)
        self.assertEqual(evidence["tabs_notification"],1)
        self.assertNotIn("never_log_me",str(evidence))

    async def test_notification_redirect_to_login_does_not_persist_old_rows(self):
        page=Page("https://www.xiaohongshu.com/notification")
        class Context:
            pages=[page,Page("https://foreign.invalid/notification")]
        async def redirect(_):
            page.url="https://www.xiaohongshu.com/login?private=1"
            return {"sampleKind":"notification","counts":{"likes":42},"likes":{"messageList":[{"id":"old"}]}}
        page.evaluate=AsyncMock(side_effect=redirect)
        evidence={}
        with patch.object(probe,"capture_enabled",return_value=True),patch.object(probe,"save_observation") as save,patch.object(probe,"save_unread") as unread:
            self.assertEqual(await probe.sample_resident(Context(),"unused",5,lambda:True,{},evidence),("no_notification_page",0))
            save.assert_not_called()
            unread.assert_not_called()
        self.assertEqual((evidence["tabs_live"],evidence["tabs_auth_route"],evidence["tabs_notification"],evidence["page_route_changed"]),(2,1,0,1))
