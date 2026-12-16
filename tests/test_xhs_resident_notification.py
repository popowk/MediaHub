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
                keeper.executemany("INSERT INTO interaction_resident_status VALUES(?,?,?,?,?,?,?)",[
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
