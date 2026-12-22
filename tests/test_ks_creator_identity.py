"""Offline identity tests for Kuaishou's public and creator views."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from mediahub.ks_creator_works import ManagerFeed, _confirm_profile, _work
from mediahub.ks_work_feed import ProfileFeed

UID="3xowner"
ROW={"photoId":"video1","caption":"test","viewCount":73}


class ManagerIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def test_verified_creator_profile_recovers_anonymous_list(self):
        feed=ManagerFeed(UID,UID)
        feed.consume("list",{"result":1,"data":{"photoList":[ROW]}})
        self.assertFalse(feed.works())
        fn=AsyncMock(return_value=({"profile":{"user_id":UID},"_creator_only":True},""))
        with patch.dict("sys.modules",{"app.browser.ks_fetcher":SimpleNamespace(fetch_ks_creator_profile=fn)}):
            await _confirm_profile(None,None,feed)
        fn.assert_awaited_once()
        self.assertEqual(feed.works(),[{"item_id":"video1","desc":"test","play_count":73}])
        feed.consume("profile",{"profile":{"user_id":"3xother"}})
        self.assertEqual(feed.error,"ks_manager_owner")
        self.assertFalse(feed.works())

    async def test_before_normalization_only_first_party_id_pair_is_accepted(self):
        for origin,expected in (("cp.kuaishou.com",1),("cp.kuaishou.com.invalid",0)):
            feed=ManagerFeed(UID,UID)
            feed.consume("list",{"userId":123,"list":[ROW]})
            async def profile(mgr,identity,*,block_media,profile_check):
                profile_check(f"https://{origin}/rest/cp/user/info",{"result":1,"userId":123,"eid":UID})
                return {"profile":{"user_id":UID}},""
            with patch.dict("sys.modules",{"app.browser.ks_fetcher":SimpleNamespace(fetch_ks_creator_profile=profile)}):
                await _confirm_profile(None,None,feed)
            self.assertEqual(len(feed.works()),expected)

    def test_late_pair_does_not_link_unrelated_siblings(self):
        feed=ManagerFeed(UID,UID)
        feed.consume("list",{"data":{"userId":123,"list":[ROW]}})
        feed.consume("profile",{"userInfo":{"userId":123},"profile":{"eid":UID}})
        self.assertFalse(feed.works())
        feed.consume("profile",{"userProfile":{"profile":{"eid":UID,"userIdStr":"123"}}})
        self.assertEqual(feed.works()[0]["item_id"],"video1")
        feed.consume("profile",{"data":{"userId":"456"}})
        self.assertFalse(feed.works())

    def test_numeric_row_cannot_authorize_anonymous_neighbor(self):
        feed=ManagerFeed(UID,"123")
        feed.consume("list",{"list":[{**ROW,"authorId":123},dict(ROW,photoId="video2"),
                                    dict(ROW,authorId=456,photoId="video3")]})
        self.assertEqual([r["item_id"] for r in feed.works()],["video1"])

    def test_split_video_fields_use_existing_public_id(self):
        video={"photoId":"public","photoInfo":{"photoId":987,"caption":"title"},"photoStats":{"playCount":0}}
        self.assertEqual(_work(video,{"public"}),{"item_id":"public","desc":"title","play_count":0})
        self.assertIsNone(_work(video,{"public","987"}))

    async def test_no_binding_from_failed_or_targeted_request(self):
        evidence=ProfileFeed()
        self.assertNotEqual(evidence.kind("https://other.example/rest/v/profile/get"),"self")
        for query,status,result in (("?userId=123",200,1),("",500,1),("",200,109)):
            response=SimpleNamespace(url="https://www.kuaishou.com/rest/v/profile/get"+query,status=status,
                request=SimpleNamespace(resource_type="fetch"),
                json=AsyncMock(return_value={"result":result,"eid":UID,"userId":123}))
            await evidence.observe_self(response,UID)
        self.assertFalse(evidence.account_numbers)
