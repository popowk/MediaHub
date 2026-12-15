import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from mediahub.xhs_comment_read import read_own_comments

class XhsCommentReadTest(unittest.IsolatedAsyncioTestCase):
    async def exercise(self,mode,raw=None,error=None,known=(),cooldown=False,token="token",category="other"):
        client=Mock()
        client.collect_note_comments=AsyncMock(return_value=raw if raw is not None else {"comments":[],"has_more":False},side_effect=error)
        service=Mock()
        service.cfg.engine=SimpleNamespace(comment_max_scrolls=6,block_media_resources=True,xhs_item_gap_seconds=2)
        service._xhs_effective_read_mode.return_value=mode
        service._xhs_family_api_in_cooldown.return_value=cooldown
        service._xhs_client.return_value=client
        browser=AsyncMock(return_value=([{"comment_id":"browser"}],""))
        result=await read_own_comments(service,1,object(),"state","","work",token,set(known),
            fetch_browser=browser,flatten=lambda rows:rows,parse=lambda row:row,
            classify=lambda exc:(category,""),hard_categories={"risk","auth","network"})
        return result,client.collect_note_comments.await_count,browser.await_count,service

    async def test_explicit_modes_and_valid_empty(self):
        result,api,browser,_=await self.exercise("hybrid")
        self.assertEqual((result,api,browser),(([],"","api","hybrid",False),1,0))
        result,api,browser,_=await self.exercise("browser")
        self.assertEqual((result[2],api,browser),("browser",0,1))
        result,api,browser,_=await self.exercise("api",error=ValueError("ordinary"))
        self.assertEqual((result[2],api,browser),("api",1,0))
        self.assertIsInstance(result[1],ValueError)

    async def test_hybrid_soft_failure_and_unknown_empty(self):
        for kwargs in ({"error":ValueError("ordinary")},{"token":""},
                       {"raw":{"comments":[],"has_more":True}}):
            result,api,browser,_=await self.exercise("hybrid",**kwargs)
            self.assertEqual((result[2],api,browser),("browser_fallback",1,1))

    async def test_never_fallback_on_auth_risk_network_or_cooldown(self):
        for category in ("auth","risk","network"):
            result,api,browser,_=await self.exercise("hybrid",error=ValueError(category),category=category)
            self.assertEqual((api,browser),(1,0))
            self.assertIsInstance(result[1],ValueError)
        result,api,browser,_=await self.exercise("hybrid",cooldown=True)
        self.assertEqual((api,browser),(0,0))
        self.assertTrue(result[1].startswith("risk_deferred:"))

    async def test_known_frontier_and_partial(self):
        result,api,browser,_=await self.exercise("hybrid",raw={"comments":[{"comment_id":"known"}],"has_more":True},known=["known"])
        self.assertEqual((result,api,browser),(([],"","api","hybrid",True),1,0))

    async def test_malformed_response_is_not_empty_or_browser_fallback(self):
        for page in ([],{"comments":None},{"comments":["invalid"]}):
            result,api,browser,_=await self.exercise("hybrid",raw=page)
            self.assertEqual((api,browser),(1,0))
            self.assertTrue(result[1].startswith("risk_ambiguous_response:"))
