import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mediahub import xhs_auto_notifications as auto
from mediahub.interaction_probe import InteractionProbe


def req(url,method="GET",kind="xhr",frame=None):
    return SimpleNamespace(url=url,method=method,resource_type=kind,frame=frame)


class Page:
    def __init__(self,labels=True):
        self.url="about:blank";self.main_frame=object();self.context=SimpleNamespace(service_workers=[])
        self.labels=labels;self.handlers={};self.clicks=[]
        self.route=AsyncMock();self.unroute=AsyncMock()
    def is_closed(self):return False
    def on(self,key,fn):self.handlers[key]=fn
    def remove_listener(self,key,fn):self.handlers.pop(key,None)
    async def goto(self,url,**opts):
        self.url=url
        if url==auto.HOME:self.emit("mentions")
    def emit(self,category,status=200):
        path="https://edith.xiaohongshu.com/api/sns/web/v1/you/"+category
        self.handlers["response"](SimpleNamespace(request=req(path,frame=self.main_frame),url=path,status=status,
                                header_value=AsyncMock(return_value=None),body=AsyncMock(return_value=b'{"data":{"messageList":[]}}')))
    def get_by_role(self,role,*,name="",exact):
        category=next((key for key,labels in auto.LABELS.items() if labels[0]==name),None)
        async def click(**opts):
            self.clicks.append(category)
            self.emit(category)
        return SimpleNamespace(count=AsyncMock(return_value=int(self.labels and category is not None and role=="tab")),
                               is_visible=AsyncMock(return_value=True),click=click)


class NotificationReadBoundary(unittest.IsolatedAsyncioTestCase):
    def test_request_guard_denies_platform_writes_and_unknown_gets(self):
        likes="https://edith.xiaohongshu.com/api/sns/web/v1/you/likes"
        self.assertTrue(auto.read_request_ok(req(likes)))
        self.assertTrue(auto.read_request_ok(req(likes,"OPTIONS","other")))
        self.assertFalse(auto.read_request_ok(req(likes,"POST")))
        self.assertFalse(auto.read_request_ok(req("https://edith.xiaohongshu.com/api/mark-read")))
        self.assertFalse(auto.read_request_ok(req("https://counterfeit.invalid/api/sns/web/v1/you/likes")))
        self.assertFalse(auto.read_request_ok(req("https://www.xiaohongshu.com/login",kind="document")))
        self.assertTrue(auto.read_request_ok(req(auto.HOME,kind="document")))

    async def test_fresh_browser_pass_reads_three_categories_without_manual_tab(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"notifications.sqlite"
            state=InteractionProbe(path)
            state.configure(True,xhs_auto=True)
            page=Page()
            result=await auto.collect_page(page,path,4,lambda:True)
            self.assertEqual(result,{"state":"ok","categories":3})
            self.assertEqual(page.clicks,["likes","connections"])
            self.assertEqual(page.url,"about:blank")
            self.assertEqual(page.handlers,{})
            self.assertNotIn(page,auto.XHS_AUTOMATED_PAGES)
            page.unroute.assert_awaited_once()

    async def test_unknown_layout_or_platform_rejection_does_not_click_retry(self):
        for selector,status,result in [(False,200,{"state":"partial","categories":1}),(True,429,{"state":"guarded","categories":0,"blocked_status":429})]:
            page=Page(selector)
            if status==429:
                raw=page.emit
                page.emit=lambda category:raw(category,status)
            with patch.object(auto,"save_observation",return_value=True):
                self.assertEqual(await auto.collect_page(page,"unused",4,lambda:True),result)
            self.assertFalse(page.clicks)

    def test_opt_in_stops_with_master_switch_and_scheduler_spaces_accounts(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"notifications.sqlite"
            probe=InteractionProbe(path)
            probe.configure(True)
            self.assertFalse(auto.enabled(path))
            self.assertFalse(auto.save_observation(path,"xhs",2,"likes",200,"messageList",0,require_xhs_auto=True))
            probe.configure(True,xhs_auto=True)
            self.assertTrue(auto.enabled(path))
            cfg=auto.XHSAuto()
            client=SimpleNamespace(xhs_auto_token="secret",interaction_probe=probe,upstream_port=9999,source="db",
                                   logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
            with patch("mediahub.catalog.accounts",return_value=[{"id":2,"status":"active"},{"id":4,"status":"active"}]),patch(
                 "mediahub.catalog.call",return_value={"state":"auth_required","categories":0}) as call,patch.object(auto.time,"monotonic",return_value=400) as clock:
                cfg.tick(client);self.assertEqual(call.call_count,1)
                self.assertGreater(cfg.due[2],400+auto.INTERVAL)
                clock.return_value=420;cfg.tick(client);self.assertEqual(call.call_count,1)
                clock.return_value=450;cfg.tick(client);self.assertEqual(call.call_count,2)
                probe.configure(False)
                clock.return_value=550;cfg.tick(client);self.assertEqual(call.call_count,2)
