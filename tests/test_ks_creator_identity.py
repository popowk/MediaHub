"""Offline identity tests for Kuaishou's public and creator views."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from mediahub.ks_creator_works import ManagerFeed, _confirm_profile, _creator_number, _work, _historical_cover_ids
from mediahub.ks_work_feed import ProfileFeed

UID="3xowner"
ROW={"photoId":"video1","caption":"test","viewCount":73}


class ManagerIdentityTest(unittest.IsolatedAsyncioTestCase):
    def test_publish_metadata_and_duplicate_manager_rows(self):
        for stamp in (1704153600,1704153600000,"2024-01-02T00:00:00Z","2024年01月02日 08:00","2024年1月2日 08:00"):
            work=_work(dict(ROW,publishTime=0,publishInfo={"publishTime":stamp},timestamp=1700000000))
            self.assertEqual(work["create_time"],1704153600)
        self.assertNotIn("create_time",_work(dict(ROW,publishTime=0)))
        nested={"photo":{"id":"video1"},"publishStatus":"预约中"}
        feed=ManagerFeed(UID)
        feed.consume("list",{"userId":UID,"photoList":[nested,nested,ROW]})
        self.assertEqual(feed.works(),[])
        self.assertEqual(feed.scheduled,1)
        self.assertEqual(feed.publications,{"video1":"scheduled"})
        pending=dict(ROW,publishStatus="预约中")
        for status,expected,pending_count in [("",0,1),("已发布",1,0),("已取消预约",0,0)]:
            feed=ManagerFeed(UID)
            feed.consume("list",{"userId":UID,"photoList":[pending,pending,dict(ROW,publishStatus=status)]})
            self.assertEqual(len(feed.works()),expected)
            self.assertEqual(feed.scheduled,pending_count)
            self.assertFalse(feed.row_mismatch or feed.unlinked)

    def test_delayed_nested_manager_list_and_rejections(self):
        feed=ManagerFeed(UID)
        self.assertEqual(feed.missing_list_reason(),"ks_manager_absent")
        feed.consume("list",{"data":{"photoList":[]}})
        self.assertFalse(feed.batches)
        self.assertEqual(feed.missing_list_reason(),"ks_manager_empty")
        feed.consume("list",{"data":{"pageData":{"userId":UID,"records":[ROW]}}})
        self.assertEqual(feed.works()[0]["item_id"],"video1")
        for extra in ({"userId":"3xforeign"},{"success":False},{"code":-1}):
            bad=ManagerFeed(UID)
            bad.consume("list",{"userId":UID,"data":{"photoList":{"list":[ROW],**extra}}})
            self.assertTrue(bad.error)
            self.assertFalse(bad.works())
        feed=ManagerFeed(UID)
        feed.consume("list",{"data":{"recommend":{"list":[ROW]}}})
        self.assertEqual(feed.missing_list_reason(),"ks_manager_shape")
        self.assertFalse(feed.works())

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
        self.assertEqual(feed.error,"ks_manager_owner_profile")
        self.assertFalse(feed.works())

    async def test_before_normalization_only_first_party_id_pair_is_accepted(self):
        for origin,expected in (("cp.kuaishou.com",1),("cp.kuaishou.com.invalid",0)):
            feed=ManagerFeed(UID,UID)
            feed.consume("list",{"userId":123,"list":[ROW]})
            async def profile(mgr,identity,*,block_media,profile_check,number_check):
                profile_check(f"https://{origin}/rest/cp/user/info",{"result":1,"userId":123,"eid":UID})
                return {"profile":{"user_id":UID}},""
            with patch.dict("sys.modules",{"app.browser.ks_fetcher":SimpleNamespace(fetch_ks_creator_profile=profile)}):
                await _confirm_profile(None,None,feed)
            self.assertEqual(len(feed.works()),expected)

    async def test_creator_first_requires_both_confirmed_public_and_numeric_account(self):
        for first,last,origin,expected in (("123","123","cp.kuaishou.com",1),
                ("123","456","cp.kuaishou.com",0),("123","123","other.invalid",0),
                ("456","456","cp.kuaishou.com",0)):
            feed=ManagerFeed(UID,UID)
            feed.consume("list",{"userId":123,"list":[ROW]})
            async def profile(*args,profile_check,number_check,**kwargs):
                profile_check("https://"+origin+"/rest/cp/user/info",{"result":1,"eid":UID})
                number_check([first],[last])
                return {"profile":{"user_id":UID}},""
            with patch.dict("sys.modules",{"app.browser.ks_fetcher":SimpleNamespace(fetch_ks_creator_profile=profile)}):
                await _confirm_profile(None,None,feed)
            self.assertEqual(len(feed.works()),expected)

    def test_saved_creator_number_is_scoped_to_account_and_session(self):
        auth={"name":"kuaishou.web.cp.api_st","domain":"cp.kuaishou.com","value":"fixture"}
        owner={"name":"userId","domain":".kuaishou.com","value":"123","expires":-1}
        def saved(*cookies):
            return json.dumps({"cookies":list(cookies)})
        identity=SimpleNamespace(account_id=3,platform="kuaishou")
        for states,expected in (
            ((saved(auth,owner),),"123"),
            ((saved(auth,owner),saved(auth,dict(owner,value="456"))),""),
            ((saved(auth,dict(owner,domain="www.kuaishou.com")),),""),
            ((saved(auth,dict(owner,domain="cp.kuaishou.com.invalid")),),""),
            ((saved(dict(auth,expires=1),owner),),""),
            ((saved(auth,dict(owner,expires=1)),),""),
            ((saved(dict(auth,name="web_st"),owner),),""),
            ((saved(auth),saved(owner)),""),
            (("broken",saved(auth,dict(owner,name="kwaiId"))),"")):
            identity.bridge_states=states
            self.assertEqual(_creator_number(identity),expected)
        identity.bridge_states=(saved(auth,owner),)
        identity.account_id=None
        self.assertEqual(_creator_number(identity),"")

    async def test_numeric_binding_requires_live_confirmation_for_anonymous_rows(self):
        for before,after,error,expected in (
                ("123","123","",1),("123","456","",0),("456","456","",0),
                ("123","123","logged_out",0),("","","",0)):
            feed=ManagerFeed("","123")
            feed.consume("list",{"list":[ROW]})
            self.assertFalse(feed.works())
            async def profile(*args,number_check,**kwargs):
                number_check([before],[after])
                return {"profile":{"user_name":"fixture"}},error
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

    def test_existing_rows_do_not_mask_new_anonymous_works(self):
        feed=ManagerFeed(UID,"123")
        feed.existing={"video1"}
        feed.consume("list",{"list":[ROW,dict(ROW,photoId="video2")]})
        self.assertEqual(len(feed.works()),1)
        self.assertTrue(feed.anonymous)
        feed.consume("profile",{"userId":123})
        self.assertEqual(len(feed.works()),2)
        self.assertFalse(feed.anonymous)

    def test_history_only_links_consistent_explicit_authors_on_distinct_public_ids(self):
        first=dict(ROW,authorId=123)
        second=dict(first,photoId="video2")
        third=dict(first,photoId="video3")
        for other,expected in ((second,3),(first,0),(dict(second,authorId=456),0),
                (dict(second,photoId="1234"),0),(dict(ROW,id="video2",authorId=123),0)):
            feed=ManagerFeed(UID)
            feed.existing={"video1","video2","1234"}
            feed.consume("list",{"userId":123,"list":[first,other,third,dict(ROW,photoId="video4")]})
            feed.link_historical_author()
            self.assertEqual(len(feed.works()),expected)
        foreign=ManagerFeed(UID,"456")
        foreign.existing={"video1","video2"}
        foreign.consume("list",{"list":[first,second,third]})
        foreign.link_historical_author()
        self.assertFalse(foreign.works())

    def test_photo_and_author_ids_are_separate(self):
        feed=ManagerFeed(UID,"123")
        feed.consume("profile",{"userId":"123","principalId":456,"eid":UID})
        self.assertFalse(feed.error)
        feed.consume("list",{"list":[
            {"workId":"w1","photoInfo":{"eid":"3xvideo","playCount":73,"authorId":123}},
            {"photoID":"w2","photo":{"author":{"userId":"456"},"playCount":12}},
            {"workId":"w3","authorId":123,"author":{"eid":"3xother"},"playCount":8}]})
        self.assertEqual(feed.works(),[{"item_id":"w1","play_count":73}])
        self.assertTrue(feed.row_mismatch)

    def test_operator_never_displaces_an_explicit_author(self):
        feed=ManagerFeed(UID,"123")
        feed.consume("list",{"list":[dict(ROW,userId=999,authorId=123,user={"id":"456"}),
            dict(ROW,photoId="video2",userId=123,authorId=999)]})
        self.assertEqual([v["item_id"] for v in feed.works()],["video1"])
        self.assertTrue(feed.row_mismatch)

    def test_secondary_ids_are_scoped_to_authenticated_manager_and_two_prior_works(self):
        for role in ("userId","principalId","authorId"):
            feed=ManagerFeed(UID,"123")
            rows=[dict(ROW,photoId="work"+str(i),**{role:999}) for i in range(3)]
            feed.consume("list",{"list":rows})
            feed.existing={"work0","work1"}
            self.assertFalse(feed.works())
            feed.session_bound=True
            self.assertEqual(len(feed.works()),0 if role=="authorId" else 3)
            self.assertNotIn("999",feed.expected)
            feed.existing={"work0"}
            self.assertFalse(feed.works())
            feed.existing.add("work1")
            feed.consume("list",{"list":[dict(ROW,**{role:666})]})
            self.assertFalse(feed.works())

    def test_cover_identity_requires_exact_known_key_and_a_photo_field(self):
        photo="3x123456789abcd"
        cover="https://p4.a.yximgs.com/upic/image.jpg?clientCacheKey="+photo+"_ev2.jpg"
        row=dict(ROW,photoId=789,coverUrl=cover)
        self.assertEqual(_historical_cover_ids([row],{photo}),{photo})
        self.assertEqual(_work(row,{photo})["item_id"],"789")
        feed=ManagerFeed(UID,"123")
        feed.existing={photo}
        feed.consume("list",{"list":[row]})
        self.assertFalse(feed.works())
        self.assertEqual(feed.row_error,"ks_manager_photo_link")
        for invalid in (cover.replace("yximgs.com","yximgs.com.example.org"),
                        cover.replace("https:","http:"),cover+"&clientCacheKey=other.jpg"):
            self.assertFalse(_historical_cover_ids([dict(row,coverUrl=invalid)],{photo}))
        self.assertEqual(_work(row,set())["item_id"],"789")
        self.assertEqual(_work({"id":789,"coverUrl":cover},{photo})["item_id"],"789")

    def test_user_alone_never_becomes_an_author(self):
        feed=ManagerFeed(UID)
        feed.existing={"video1","video2"}
        feed.consume("list",{"list":[dict(ROW,userId=789),dict(ROW,photoId="video2",userId=789)]})
        feed.link_historical_author()
        self.assertNotIn("789",feed.expected)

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
