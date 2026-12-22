"""Replay the installed CreatorHub sync entrypoint with a fake DB and recorded-shape page.

The fixture uses no real account, credentials, private works, or network access.
"""
from __future__ import annotations

import ast
import asyncio
import json
import random
from unittest.mock import patch
import re
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from mediahub.account_sync import failure_reason, work_failure_code
from mediahub.ks_work_feed import EDITS, ERRORS, PROFILE_RECOVERY, PROFILE_SCOPE, PROFILE_ID_EDITS, HUB_ID_EDITS, WEB_SELF_EDITS, CREATOR_SELF_EDITS
from mediahub.logs import log_issue_summary
from mediahub.xhs_stats_patch import all_edits, transform


def installed(root, path):
    raw = (root / path).read_bytes()
    new, status = transform(path, raw)
    assert status == "applied", (path, status)
    # Check direct upgrade from previous release, not just an unpatched developer checkout.
    old = raw.replace(b"\r\n", b"\n")
    for before, after in all_edits(path)[:-len(EDITS[path])]:
        assert old.count(before.encode()) == 1
        old = old.replace(before.encode(), after.encode(), 1)
    final=CREATOR_SELF_EDITS if path=="app/browser/ks_fetcher.py" else HUB_ID_EDITS
    previous=old
    for before,after in EDITS[path][:-len(final)]:
        previous=previous.replace(before.encode(),after.encode(),1)
    assert transform(path,previous)==(new.replace(b"\r\n",b"\n"),"applied")
    if path=="app/browser/ks_fetcher.py":
        released=old
        for before,after in EDITS[path][:-len(PROFILE_SCOPE+PROFILE_RECOVERY+PROFILE_ID_EDITS+WEB_SELF_EDITS+CREATOR_SELF_EDITS)]:
            released=released.replace(before.encode(),after.encode(),1)
        assert transform(path,released)[0]==new.replace(b"\r\n",b"\n")
        for before,after in PROFILE_RECOVERY:
            released=released.replace(before.encode(),after.encode(),1)
        assert transform(path,released)[0]==new.replace(b"\r\n",b"\n")
    assert old != new
    assert transform(path, old)[0] == new.replace(b"\r\n", b"\n")
    assert transform(path, old + b"# local edit\n")[1] == "skipped_unrecognized_source"
    return new


def load_funcs(ns, src, names):
    tree = ast.parse(src)
    functions = [n for n in tree.body if getattr(n, "name", None) in names]
    assert {n.name for n in functions} == set(names)
    for n in functions:
        n.decorator_list = []  # No server listener in the offline replay.
    exec(compile("from __future__ import annotations\n" + ast.unparse(
        ast.Module(body=functions, type_ignores=[])), "<pinned-sync>", "exec"), ns)


class HttpError(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail


def verify(root):
    root = Path(root)
    ns = dict(re=re, _log=Mock(), human_wait=AsyncMock(), _ks_human_scroll=AsyncMock(),
              DEFAULT_HUMAN_ENGINE=SimpleNamespace(rng=random.Random(2)), datetime=datetime,
              HTTPException=HttpError, OperationKind=Mock(), DouyinAccount=Mock(),
              AccountWork=Mock(side_effect=lambda **kwargs: kwargs), select=Mock(),
              thumb_cache=Mock(), account_profiles_service=Mock(), douyin_client_environment=Mock())
    fetcher = installed(root, "app/browser/ks_fetcher.py")
    # Execute the installed homepage reader; simulate only platform I/O.
    home=dict(ns,asyncio=asyncio,json=json,_detect_ks_login_prompt=AsyncMock(return_value=False),
              _read_ks_web_cookies=AsyncMock(return_value=([{"name":"userId","value":"123"},
                  {"name":"web_st"}],True)),_KS_GQL_JS="",_VISION_PROFILE_QUERY="")
    load_funcs(home,fetcher,{"fetch_ks_self_profile","_extract_rest_profile","_is_ks_web_auth_cookie","_dig_profile"})
    # Preserve actual browser functions, endpoints and output normalizer.
    for n in ast.parse(fetcher).body:
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
            if n.targets[0].id in {"GRAPHQL_API", "PROFILE_URL", "PROFILE_FEED_API"}:
                ns[n.targets[0].id] = ast.literal_eval(n.value)
    load_funcs(ns, fetcher, {"fetch_ks_videos","_rf","_feed_id","_feed_ts","_ks_page_reaches_boundary",
                             "_dig_profile","_dig_rest_feeds","_dig_feeds"})
    load_funcs(ns, installed(root, "app/browser/hub_works.py"), {"fetch_account_works", "_norm_ks_work"})
    load_funcs(ns, (root/"app/browser/hub_common.py").read_bytes(), {"_num","_first"})
    api = "app/api/account_works.py"
    api_raw = (root/api).read_bytes()
    load_funcs(ns, transform(api,api_raw)[0] or api_raw, {"sync_account_works"})
    host = "https://www.kuaishou.com"
    uid = "3xfixture12345"
    item = {"photo":{"id":"work1","caption":"fixture", "viewCount":73}}
    profile = {"profile":{"user_id":"123", "eid":uid}}
    good = ("/rest/v/profile/feed", 200, {"result":1,"feeds":[], "data":{"feeds":[item]}})

    async def run(events, p=profile, incoming="123", route=None, expected="", snapshot=None, manager=(), home_profile=None):
        async def submit(account_id, operation, label, read, empty_result):
            assert (account_id,label,empty_result)==(3,"account-works:3",[])
            return await read()

        seen=[]; opened=[]
        class FakePage:
            context=object()
            def on(self, event, callback):
                assert event=="response"
                self.callback=callback
            async def goto(self, url, **kwargs):
                opened.append(url)
                self.url = host+route if route is not None else url
                creator=url.startswith("https://cp.kuaishou.com/")
                current=manager if creator else events
                if url==host+"/new-reco":
                    current=[("/rest/v/profile/get",200,home_profile)]
                for path,status,body,*ops in current:
                    response=SimpleNamespace(url=("https://cp.kuaishou.com" if creator else host)+path,status=status,
                        request=SimpleNamespace(resource_type="xhr",method="GET",post_data=json.dumps(
                            (ops[0] if isinstance(ops[0],dict) else {"operationName":ops[0]}) if ops else {})),
                        json=AsyncMock(return_value=body,side_effect=body if isinstance(body,Exception) else None))
                    if creator:
                        self.callback(response)
                    else:
                        await self.callback(response)
            def remove_listener(self,*args):
                self.callback=None
            def get_by_text(self,*args):
                return SimpleNamespace(first=SimpleNamespace(is_visible=AsyncMock(return_value=False)))
            def locator(self,*args):
                return SimpleNamespace(count=AsyncMock(return_value=0))
            async def text(self):
                return ""
            async def evaluate(self,script,user):
                if self.url==host+"/new-reco":
                    return {}
                assert user==uid and "__APOLLO_STATE__" in script
                return snapshot
            close=AsyncMock()

        mgr=SimpleNamespace(new_page=AsyncMock(side_effect=lambda *a:FakePage()),identity_for=Mock())
        ns["app_runtime"]=SimpleNamespace(engine=SimpleNamespace(guarded_read_pair=submit,
            _proxy_bad=lambda account:False),browser=mgr,cfg=SimpleNamespace(engine=SimpleNamespace()))
        acc=SimpleNamespace(id=3,status="active",nickname="fixture",douyin_id="",platform="kuaishou",
                            proxy="",sec_uid=incoming,aweme_count=0)
        db=Mock(); db.get.side_effect=[acc,None]
        db.exec.return_value.first.return_value=None
        db.add.side_effect=seen.append
        ns["get_session"]=lambda:nullcontext(db)
        ns["fetch_ks_self_profile"]=AsyncMock(return_value=(p,""))
        try:
            reader=SimpleNamespace(fetch_ks_self_profile=home["fetch_ks_self_profile"],
                                   fetch_ks_creator_profile=AsyncMock(return_value=({},"no_profile_data")))
            with patch.dict("sys.modules",{"app.browser.ks_fetcher":reader} if home_profile else {}):
                ret=await ns["sync_account_works"](3)
        except HttpError as exc:
            assert exc.status==400 and expected and expected in exc.detail,(exc.detail,expected)
            assert not seen
        else:
            assert not expected and ret["ok"] and ret["fetched"]==ret["added"]==1,ret
            assert seen[0]["item_id"]=="work1" and seen[0]["play_count"]==73
        if incoming.isdecimal():
            ns["fetch_ks_self_profile"].assert_awaited_once()
        else:
            ns["fetch_ks_self_profile"].assert_not_awaited()
        return opened

    assert asyncio.run(run([good]))==[host+"/profile/"+uid]
    assert asyncio.run(run([good],incoming=uid))==[host+"/profile/"+uid]
    assert asyncio.run(run([],p={"profile":{"user_id":"123"}},expected="刷新"))==[]
    assert asyncio.run(run([],p={"profile":{"user_id":"999","eid":uid}},expected="刷新"))==[]
    assert asyncio.run(run([],p={"profile":{"eid":uid,"encryptedUserId":"3xelse"}},expected="刷新"))==[]
    g={"data":{"visionProfilePhotoList":{"feeds":[item]}}}
    asyncio.run(run([("/graphql",200,g,"visionProfilePhotoList")]))
    search={"data":{"visionSearchPhoto":{"feeds":[item]}}}
    asyncio.run(run([("/graphql",200,search,"visionSearchPhoto")],expected="ks_feed_absent"))
    asyncio.run(run([("/rest/v/profile/feed",200,{"feeds":[]})],expected="ks_feed_empty"))
    asyncio.run(run([("/rest/v/profile/feed",200,{"feeds":[{}]})],expected="ks_feed_rows"))
    asyncio.run(run([("/rest/v/profile/feed",200,{"redacted":42})],expected="ks_feed_shape"))
    asyncio.run(run([("/rest/v/profile/feed",200,ValueError())],expected="ks_feed_unreadable"))
    asyncio.run(run([("/rest/v/profile/feed",403,{"feeds":[item]}),good],expected="ks_feed_forbidden"))
    asyncio.run(run([("/rest/v/profile/feed",429,{}),good],expected="rate_limit"))
    asyncio.run(run([("/rest/v/profile/feed",401,{}),good],expected="logged_out"))
    asyncio.run(run([good],route="/profile/3xother",expected="ks_profile_changed"))
    asyncio.run(run([good],route="/login",expected="logged_out"))
    server=("/rest/v/profile/feed",503,{})
    cached=[{"author_id":uid,**item}]
    asyncio.run(run([server],snapshot=cached))
    asyncio.run(run([good,server]))
    asyncio.run(run([("/rest/v/profile/feed",302,{}),good]))
    asyncio.run(run([server],snapshot=[{"author_id":"3xother",**item}],expected="ks_feed_server"))
    asyncio.run(run([("/rest/v/profile/feed",403,{})],snapshot=cached,expected="ks_feed_forbidden"))
    failed=("/rest/v/profile/feed",200,{"result":2,"feeds":[{"photo":{"id":"discard"}}]})
    asyncio.run(run([failed],snapshot=cached,expected="ks_rest_business:code=2"))
    from mediahub.ks_creator_works import ManagerFeed, _kind
    assert _kind("https://cp.kuaishou.com.invalid/rest/cp/works/list")==""
    assert _kind("https://cp.kuaishou.com/rest/cp/works/recommend/list")==""
    anonymous=ManagerFeed(uid,uid)
    anonymous.existing={"work1"}
    anonymous.consume("list",{"result":1,"data":{"list":[
        {"photoId":"work1","caption":"fixture","photoViewCount":"73"},
        {"photoId":"work2","caption":"unknown","photoViewCount":99},
        {"photoId":"work1","caption":"wrong","eid":"3xother","photoViewCount":150}]}})
    assert anonymous.works()==[{"item_id":"work1","desc":"fixture","play_count":73}]
    rest109=("/rest/v/profile/feed",200,{"result":109,"feeds":[{"photo":{"id":"discard"}}]})
    cp_list="/rest/cp/works/v2/video/pc/photo/list"
    cp_good=(cp_list,200,{"result":1,"data":{"photoList":[{"photoId":"work1","caption":"fixture","playCount":73}]}})
    cp_profile=("/rest/cp/user/info",200,{"result":1,"data":{"userId":123,"eid":uid}})
    assert asyncio.run(run([rest109],manager=[cp_good,cp_profile]))==[host+"/profile/"+uid,
                                                                     "https://cp.kuaishou.com/article/manage/video"]
    asyncio.run(run([rest109],manager=[cp_profile,cp_good,(cp_list,403,{})],expected="ks_feed_forbidden"))
    asyncio.run(run([rest109],manager=[cp_good,("/rest/cp/user/info",200,{"data":{"eid":"3xother"}})],
                    expected="ks_manager_owner"))
    # A stored 3x profile ID and a numeric-only creator response are not
    # comparable until the signed-in page provides an exact identity pair.
    number=("/rest/cp/user/info",200,{"result":1,"data":{"userId":"123"}})
    # Main profile tab lacks the self response; manager knows only a number.
    own={"result":1,"eid":uid,"userName":"fixture"}
    opened=asyncio.run(run([rest109],incoming=uid,manager=[number,cp_good],home_profile=own))
    assert opened[-1]==host+"/new-reco" and len(opened)==3
    numeric_rows=(cp_list,200,{"list":[{"photoId":"work1","authorId":123,"viewCount":73}]})
    asyncio.run(run([rest109],incoming=uid,manager=[numeric_rows],home_profile=dict(own,userId=123)))
    asyncio.run(run([rest109],incoming=uid,manager=[number,cp_good],home_profile=dict(own,userId=456),
                    expected="ks_manager_owner"))
    web_self=("/rest/v/profile/get",200,{"result":1,"userId":"123","eid":uid})
    assert asyncio.run(run([web_self,rest109],incoming=uid,manager=[number,cp_good]))[-1].endswith("/article/manage/video")
    asyncio.run(run([rest109],incoming=uid,manager=[number,cp_good,cp_profile]))
    asyncio.run(run([rest109],incoming=uid,manager=[cp_good,
        ("/rest/cp/account/userInfo",200,{"data":{"userProfile":{"profile":{"encryptedUserId":uid}}}})]))
    other_self=("/rest/v/profile/get",200,{"result":1,"userId":"123","eid":"3xother"})
    assert asyncio.run(run([other_self,rest109],incoming=uid,manager=[cp_good,number],
                           expected="ks_manager_owner"))==[host+"/profile/"+uid]
    asyncio.run(run([web_self,rest109],incoming=uid,manager=[cp_good,("/rest/cp/user/info",200,
                    {"data":{"userId":999}})],expected="ks_manager_owner"))
    for msg,expected in (("需登录","logged_out"),("安全验证","ks_feed_forbidden"),("频繁","rate_limit")):
        refused=(*rest109[:2],{"result":109,"message":msg})
        assert asyncio.run(run([refused],manager=[cp_good,cp_profile],expected=expected))==[host+"/profile/"+uid]
    asyncio.run(run([good,failed]))
    asyncio.run(run([failed,("/graphql",200,g,"visionProfilePhotoList")]))
    asyncio.run(run([good,("/rest/v/profile/feed",200,{"result":2,"error_msg":"需要验证"})],
                    expected="ks_feed_forbidden"))
    asyncio.run(run([("/graphql",200,{"errors":[{"message":"unknown"}]},"visionProfilePhotoList")],
                    expected="ks_graphql_business"))
    asyncio.run(run([good,("/graphql",200,{"errors":[{"extensions":{"code":"UNAUTHENTICATED"}}]},
                    "visionProfilePhotoList")],expected="logged_out"))
    asyncio.run(run([("/rest/v/profile/feed?userId=3xother",403,{}),good]))
    asyncio.run(run([("/graphql",200,g,{"operationName":"visionProfilePhotoList","variables":{"userId":"3xother"}})],
                    expected="ks_feed_absent"))
    asyncio.run(run([("/rest/v/profile/feed",200,good[2],{"user_id":"3xother"})],expected="ks_feed_absent"))
    for code,label in ERRORS.items():
        detail=failure_reason({"error":f"未抓到作品:{code}(详情见服务端控制台日志)"},"kuaishou")
        assert detail==label and work_failure_code(detail)==code
        line="2026-12-18 10:48:07,531 INFO detail "+json.dumps(
            {"platform":"kuaishou","task":"work_sync","state":"failed","failure_code":code})
        assert log_issue_summary([line])["issues"][0]["reason"]==label
    print("Kuaishou own-work sync: HTTP-entrypoint offline cases + reason-code and pinned-upgrade checks passed")


if __name__=="__main__":
    import sys
    verify(sys.argv[1])
