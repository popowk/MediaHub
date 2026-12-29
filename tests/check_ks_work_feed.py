"""Replay the installed CreatorHub sync entrypoint with a fake DB and recorded-shape page.

The fixture uses no real account, credentials, private works, or network access.
"""
from __future__ import annotations

import ast
import asyncio
import json
from contextvars import Context
from unittest.mock import patch
import re
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from mediahub.account_sync import failure_reason, work_failure_code
from mediahub.ks_work_feed import EDITS, ERRORS, PROFILE_RECOVERY, PROFILE_SCOPE, PROFILE_ID_EDITS, CREATOR_ONLY_HUB, WEB_SELF_EDITS, CREATOR_SELF_EDITS
from mediahub.logs import log_issue_summary
from mediahub.xhs_stats_patch import COMMENT_PAGE_EDITS, KS_COVERAGE_EDITS, WORK_TIMING_EDITS, all_edits, blob_sha, transform
from mediahub.work_timing import mark_first_verified_page, track_verified_page


def installed(root, path):
    raw = (root / path).read_bytes()
    new, status = transform(path, raw)
    assert status == "applied", (path, status)
    # Check direct upgrade from previous release, not just an unpatched developer checkout.
    old = raw.replace(b"\r\n", b"\n")
    for before, after in all_edits(path)[:-len(EDITS[path])]:
        assert old.count(before.encode()) == 1
        old = old.replace(before.encode(), after.encode(), 1)
    final=CREATOR_SELF_EDITS if path=="app/browser/ks_fetcher.py" else CREATOR_ONLY_HUB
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


def verify_history_query():
    # Native migration and browser CI have the same SQLModel as CreatorHub.
    try:
        from sqlmodel import SQLModel, Field, Session, create_engine
    except ModuleNotFoundError as exc:
        if exc.name=="sqlmodel":
            return
        raise
    from mediahub.ks_creator_works import _previous_works
    class HistoryFixture(SQLModel,table=True):
        id:int=Field(primary_key=True)
        create_time:int=1704153657
        item_id:str
        account_id:int
        platform:str
    from mediahub.ks_creator_comments import _prior_roots
    class LocalRootFixture(SQLModel,table=True):
        id:int=Field(primary_key=True)
        platform:str="kuaishou"
        watch_id:int=0
        aweme_id:str="exclusive"
        comment_id:str="r"
        text:str="sample"
        user_nickname:str="tester"
        create_time:int=1704153660
        reply_to:str=""
    engine=create_engine("sqlite://")
    HistoryFixture.__table__.create(engine)
    LocalRootFixture.__table__.create(engine)
    with Session(engine) as db:
        for i,(work,account,platform) in enumerate((
                ("exclusive",3,"kuaishou"),("exclusive",5,"xhs"),
                ("shared",3,"kuaishou"),("shared",4,"kuaishou"),
                ("other",4,"kuaishou"),("different",3,"douyin")),1):
            db.add(HistoryFixture(id=i,item_id=work,account_id=account,platform=platform))
        db.add_all([LocalRootFixture(id=1),LocalRootFixture(id=2,platform="xhs"),LocalRootFixture(id=3,watch_id=9)])
        db.commit()
    with patch.dict("sys.modules",{"app.db":SimpleNamespace(get_session=lambda:Session(engine)),
                                  "app.models":SimpleNamespace(AccountWork=HistoryFixture,CommentRecord=LocalRootFixture)}):
        assert _previous_works(SimpleNamespace(account_id=3))=={"exclusive"}
        times={}
        assert _previous_works(SimpleNamespace(account_id=3),times)=={"exclusive"}
        assert times=={"exclusive":1704153657}
        assert _prior_roots(3,"exclusive","123456789",["r"])==[("exclusive","r","sample","tester",1704153660,"")]
        assert _prior_roots(4,"exclusive","123456789",["r"]) is None
        assert _prior_roots(3,"shared","123456789",["r"]) is None
        assert _prior_roots(3,"exclusive","other",["r"]) is None
    engine.dispose()


async def verify_timing_scope():
    async def record(lane,when):
        async def read():
            await asyncio.sleep(0)
            with patch("mediahub.work_timing.epoch_ms",return_value=when):
                mark_first_verified_page()
            await asyncio.sleep(0)
            mark_first_verified_page()
        await track_verified_page(read,lane)()

    left,right,failed={},{},{}
    await asyncio.gather(record(left,11),record(right,22))
    async def fail():
        raise RuntimeError("fixture")
    async def outer():
        try:
            await track_verified_page(fail,failed)()
        except RuntimeError:
            with patch("mediahub.work_timing.epoch_ms",return_value=33):
                mark_first_verified_page()
    restored={}
    await track_verified_page(outer,restored)()
    assert left=={"first_verified_page_ms":11} and right=={"first_verified_page_ms":22}
    assert restored=={"first_verified_page_ms":33} and not failed


def verify_creator_read(installed_api,patched_engine):
    """Start at the installed HTTP handler and prove the creator-only save path."""
    import sys
    from types import ModuleType
    account=SimpleNamespace(status="active",platform="kuaishou",sec_uid="u",login_revision=7,
        storage_state="",creator_storage_state="",proxy="")
    work=SimpleNamespace(account_id=3,platform="kuaishou",item_id="mine",xsec_token="",desc="")
    identity=SimpleNamespace(account_id=3)
    current=Mock()
    current.get.return_value=work
    account_db=Mock()
    account_db.get.return_value=account
    account_db.exec.return_value.all.return_value=[]
    saved=Mock()
    saved.get.return_value=account
    saved.exec.return_value.all.return_value=[3]
    saved.exec.return_value.first.return_value=None
    models=ModuleType("app.models")
    models.AccountWork=Mock()
    models.CommentRecord=Mock(side_effect=lambda **fields: fields)
    service=Mock()
    service._proxy_bad.return_value=False
    service.browser.identity_for.return_value=identity
    runtime=SimpleNamespace(engine=service)
    ns=dict(app_runtime=runtime,select=Mock(),DouyinAccount=Mock(),AccountWork=models.AccountWork,
            CommentRecord=models.CommentRecord,douyin_client_environment=Mock(),HTTPException=HttpError,
            XhsApiError=RuntimeError,RednoteApiError=RuntimeError)
    load_funcs(ns,installed_api,{"sync_creator_comments","sync_work_comments"})
    method=next(n for n in ast.walk(ast.parse(patched_engine)) if isinstance(n,ast.AsyncFunctionDef)
                and n.name=="_sync_work_comments_locked")
    load_funcs(ns,ast.unparse(method),{"_sync_work_comments_locked"})
    service._sync_work_comments_locked=ns["_sync_work_comments_locked"].__get__(service)
    service.sync_work_comments=service._sync_work_comments_locked
    read=AsyncMock(return_value=([dict(comment_id="cid",text="test",create_time=1700000000,
                 reply_to="",user_nickname="test",like_count=0)],"ks_comments_partial"))
    def run():
        ns["get_session"]=Mock(side_effect=[nullcontext(current),nullcontext(current),
                                             nullcontext(account_db),nullcontext(saved)])
        return asyncio.run(ns["sync_creator_comments"](11))
    with patch.dict(sys.modules,{"app.models":models}),patch("mediahub.ks_creator_works.read_creator_works",read):
        result=run()
        read.assert_awaited_once_with(service.browser,identity,"u",comment_item="mine")
        assert result["partial"] and not result["ok"] and result["added"]==1
        row=saved.add.call_args.args[0]
        assert (row["platform"],row["aweme_id"],row["watch_id"])==("kuaishou","mine",0)
        saved.get.return_value=SimpleNamespace(platform="kuaishou",status="active",login_revision=8,sec_uid="u")
        try:
            run()
        except HttpError as exc:
            assert "ks_comments_scope" in exc.detail
        else:
            raise AssertionError("stale session persisted comments")
        saved.add.assert_called_once()


def verify(root):
    verify_history_query()
    asyncio.run(verify_timing_scope())
    root = Path(root)
    ns = dict(re=re, _log=Mock(), human_wait=AsyncMock(), _ks_human_scroll=AsyncMock(),
              datetime=datetime,
              HTTPException=HttpError, OperationKind=Mock(), DouyinAccount=Mock(),
              AccountWork=Mock(side_effect=lambda **kwargs: kwargs), select=Mock(),
              thumb_cache=Mock(), account_profiles_service=Mock(), douyin_client_environment=Mock())
    installed(root,"app/browser/ks_fetcher.py")
    for path in ("app/engine/health_probes.py","app/services/account_profiles.py"):
        content,status=transform(path,(root/path).read_bytes())
        assert status=="applied" and content.count(b"await fetch_ks_creator_profile(")==1
        assert b"await fetch_ks_self_profile(" not in content
    load_funcs(ns, installed(root, "app/browser/hub_works.py"), {"fetch_account_works", "_norm_ks_work"})
    load_funcs(ns, (root/"app/browser/hub_common.py").read_bytes(), {"_num","_first"})
    api = "app/api/account_works.py"
    api_raw = (root/api).read_bytes()
    engine="app/engine/work_sync.py"
    patched_engine,status=transform(engine,(root/engine).read_bytes())
    assert status=="applied" and b"await fetch_ks_comments(" not in patched_engine
    assert b"await read_creator_works(" in patched_engine and b"current.login_revision != ks_revision" in patched_engine
    assert transform(engine,patched_engine)==(None,"already_fixed")
    for name,old,stage in ((engine,(root/engine).read_bytes(),len(KS_COVERAGE_EDITS[engine])),(api,api_raw,2)):
        previous=old.replace(b"\r\n",b"\n")
        for before,after in all_edits(name)[:-stage]:
            assert previous.count(before.encode())==1
            previous=previous.replace(before.encode(),after.encode(),1)
        result,status=transform(name,previous)
        assert status=="applied" and result==transform(name,old)[0].replace(b"\r\n",b"\n")
    installed_api,status=transform(api,api_raw)
    assert status=="applied"
    assert b"/creator-comments/sync" in installed_api and b'"read_creator_works" not in' in installed_api
    verify_creator_read(installed_api,patched_engine)
    # 747 and #216 installed the same account-works file, before stage instrumentation.
    previous=api_raw.replace(b"\r\n",b"\n")
    for before,after in all_edits(api)[:-len(WORK_TIMING_EDITS[api])-len(COMMENT_PAGE_EDITS[api])-len(KS_COVERAGE_EDITS[api])]:
        assert previous.count(before.encode())==1
        previous=previous.replace(before.encode(),after.encode(),1)
    assert blob_sha(previous)=="44dfa97affcd56bf7d60fcecdead51239e365a86"
    assert transform(api,previous)==(installed_api.replace(b"\r\n",b"\n"),"applied")
    for before,after in WORK_TIMING_EDITS[api]+COMMENT_PAGE_EDITS[api]:
        assert previous.count(before.encode())==1
        previous=previous.replace(before.encode(),after.encode(),1)
    assert blob_sha(previous)=="d0573fd77b4b1bd485269426d3511e6fdbd6ca96"
    assert transform(api,previous)==(installed_api.replace(b"\r\n",b"\n"),"applied")
    for before,after in KS_COVERAGE_EDITS[api][:4]:
        assert previous.count(before.encode())==1
        previous=previous.replace(before.encode(),after.encode(),1)
    assert transform(api,previous)==(installed_api.replace(b"\r\n",b"\n"),"applied")
    assert transform(api,installed_api)==(None,"already_fixed")
    assert transform(api,previous+b"# local edit\n")[1]=="skipped_unrecognized_source"
    load_funcs(ns, installed_api, {"sync_account_works"})
    from mediahub.ks_creator_works import MANAGER, ManagerFeed, _kind
    host="https://cp.kuaishou.com"
    uid="3xfixture12345"

    async def run(events, incoming="123", route=None, expected="", saved="", profile=None, live=(),
                  pages=(), expected_items=("work1",), delayed_from_first=None, expected_clicks=None,
                  background=False, fail_commit=False, guarded_result=None, platform="kuaishou", history=(), stored=(), late_anchor=False, late_profile=None, omitted=0, preserve=None, scheduled=0, metadata=None):
        timeline=[]
        landmarks={}
        def tick():
            value=1_900_000_000_000+len(timeline)
            timeline.append(value)
            return value
        async def submit(account_id, operation, label, read, empty_result):
            assert (account_id,label,empty_result)==(3,"account-works:3",[])
            # Execute the callback in a clean context, as a separately scheduled worker may.
            value=guarded_result if guarded_result is not None else await Context().run(asyncio.create_task,read())
            landmarks["guard_return"]=tick()
            return value

        seen=[]; opened=[]; clicks=[]; tabs=[]
        class ReplayQueue(asyncio.Queue):
            async def get(self):
                # Each replay step emits its recorded events before returning.
                if self.empty():
                    raise asyncio.TimeoutError
                return self.get_nowait()

        class FakePage:
            context=object()
            def __init__(self):
                tabs.append(self)
                self.callbacks={}
                self.pending=None
            def on(self, event, callback):
                self.callbacks[event]=callback
            def start_response(self, event):
                path,status,body=event
                request=Mock(url=host+path,resource_type="xhr",method="GET")
                self.callbacks["request"](request)
                read=AsyncMock(side_effect=body) if isinstance(body,Exception) else AsyncMock(return_value=body)
                return SimpleNamespace(url=request.url,status=status,request=request,json=read)
            def emit(self, events):
                for event in events:
                    self.callbacks["response"](self.start_response(event))
            async def goto(self, url, **kwargs):
                opened.append(url)
                self.url = host+route if route is not None else url
                self.emit(events)
                if delayed_from_first:
                    self.pending=self.start_response(delayed_from_first)
            async def next_page(self, **kwargs):
                batch=pages[len(clicks)]
                clicks.append(tick())
                if self.pending is not None:
                    self.callbacks["response"](self.pending)
                    self.pending=None
                self.emit(batch)
            def remove_listener(self,event,callback):
                assert self.callbacks.pop(event)==callback
            def get_by_text(self,*args):
                return SimpleNamespace(first=SimpleNamespace(is_visible=AsyncMock(return_value=False)))
            def locator(self,*args):
                button=SimpleNamespace(is_visible=AsyncMock(return_value=True),
                    is_enabled=AsyncMock(return_value=len(clicks)<len(pages)),
                    evaluate=AsyncMock(return_value=False),click=self.next_page)
                return SimpleNamespace(count=AsyncMock(return_value=int(bool(pages))),first=button)
            close=AsyncMock()

        identity=SimpleNamespace(account_id=3,platform="kuaishou",bridge_states=(
            json.dumps({"cookies":[{"name":"userId","value":saved,"domain":".kuaishou.com"},
                {"name":"kuaishou.web.cp.api_st","value":"fixture","domain":"cp.kuaishou.com"}]}),))
        mgr=SimpleNamespace(new_page=AsyncMock(side_effect=lambda *a:FakePage()),identity_for=Mock(return_value=identity))
        ns["progress_hub"]=Mock()
        ns["asyncio"]=asyncio
        ns["app_runtime"]=SimpleNamespace(engine=SimpleNamespace(guarded_read_pair=submit,
            _proxy_bad=lambda account:False),browser=mgr,cfg=SimpleNamespace(engine=SimpleNamespace()),
            _background_tasks=set())
        acc=SimpleNamespace(id=3,status="active",nickname="fixture",douyin_id="",platform=platform,
                            proxy="",sec_uid=incoming,aweme_count=0)
        db=Mock(); db.get.side_effect=[acc,acc if omitted else None]
        prior={item:SimpleNamespace(item_id=item,account_id=3,platform="kuaishou",play_count=2)
               for item in stored}
        if metadata:
            for item in metadata:
                prior[item].create_time=0
                prior[item].cover_url=""
            prior[stored[-1]].create_time=1600000000
            prior[stored[-1]].cover_url="https://p2.a.yximgs.com/old.jpg"
        if preserve:
            prior[preserve].like_count=10
            prior[preserve].fetched_at="previous"
        db.exec.return_value.first.side_effect=lambda:prior.get(expected_items[len(seen)]) if prior else None
        db.add.side_effect=seen.append
        def commit():
            landmarks["db_commit"]=tick()
            if fail_commit:
                raise RuntimeError("commit fixture")
        db.commit.side_effect=commit
        ns["get_session"]=lambda:nullcontext(db)
        ns["fetch_ks_self_profile"]=AsyncMock(side_effect=AssertionError("main site"))
        ns["fetch_ks_videos"]=AsyncMock(side_effect=AssertionError("main site"))
        reader=SimpleNamespace(fetch_ks_self_profile=ns["fetch_ks_self_profile"],
                               fetch_ks_creator_profile=AsyncMock(return_value=profile or ({},"no_profile_data")))
        if live:
            reader._read_ks_creator_cookies=AsyncMock(side_effect=[
                ([{"name":"userId","value":number},{"name":"kuaishou.web.cp.api_st"}],True) for number in live])
            reader._is_ks_creator_auth_cookie=lambda key:key=="kuaishou.web.cp.api_st"
            if late_profile:
                original=reader._read_ks_creator_cookies
                async def emit_late(context):
                    result=await original(context)
                    if original.await_count==3:
                        tabs[0].emit([late_profile])
                    return result
                reader._read_ks_creator_cookies=emit_late
        try:
            with patch.dict("sys.modules",{"app.browser.ks_fetcher":reader}), patch(
                    "mediahub.ks_creator_works._previous_works",return_value=set(history)), patch(
                    "mediahub.ks_creator_works.asyncio.Queue",ReplayQueue), patch(
                    "mediahub.work_timing.time_ns",side_effect=lambda:tick()*1_000_000), patch(
                    "mediahub.xhs_stats_patch.save_ks_partial",return_value=1) as save_partial, patch(
                    "mediahub.work_timing.save_creator_publications") as states:
                ret=await ns["sync_account_works"](3,async_mode=background)
                if background:
                    assert ret["queued"] and ret["async"] and not any(k.endswith("_ms") for k in ret)
                    await asyncio.gather(*ns["app_runtime"]._background_tasks)
                    report=ns["progress_hub"].upsert.call_args.kwargs
                    if expected:
                        assert report["status"]=="failed" and expected in report["error"],report
                    if omitted:
                        assert "未写入" in report["phase_label"],report
                    ret=report["extra"]["result"]
        except HttpError as exc:
            assert exc.status==400 and expected and expected in exc.detail,(exc.detail,expected)
            assert not seen
            db.commit.assert_not_called()
        else:
            keys={k for k in ret if k.endswith("_ms")}
            if expected:
                assert background and "source_db_committed_ms" not in ret
                if fail_commit:
                    db.commit.assert_called_once()
                    assert keys=={"reader_result_ms","first_verified_page_ms"}
                    assert ret["reader_result_ms"]<landmarks["db_commit"]
                else:
                    db.commit.assert_not_called()
                    assert not seen and keys==({"first_verified_page_ms"} if clicks else set()),ret
            elif ret.get("skipped"):
                assert guarded_result and not keys and not seen
                db.commit.assert_not_called()
            else:
                assert ret["ok"] and ret["fetched"]==len(expected_items),ret
                assert ret.get("ks_omitted_rows",0)==omitted,ret
                assert ret.get("ks_scheduled_rows",0)==scheduled,ret
                if scheduled and any("reserved" in str(e) for e in events):
                    states.assert_called_once_with(3,{"reserved":"scheduled"})
                    assert "reserved" not in json.dumps(ret)
                if preserve:
                    save_partial.assert_called_once()
                    owner,when,updates=save_partial.call_args.args
                    assert owner==3 and len(updates)==1 and updates[0]["item_id"]==preserve
                    assert updates[0]["play_count"]==73 and "like_count" not in updates[0]
                    assert ret["ks_metric_rows"]==1
                else:
                    save_partial.assert_not_called()
                assert ret["added"]==len(expected_items)-len(prior),ret
                if metadata:
                    for item,values in metadata.items():
                        assert (prior[item].create_time,prior[item].cover_url)==values,prior[item]
                    assert prior[stored[-1]].create_time==1600000000
                    assert prior[stored[-1]].cover_url=="https://p2.a.yximgs.com/old.jpg"
                for row,item in zip(seen,expected_items,strict=True):
                    if item in prior:
                        assert row is prior[item] and row.item_id==item
                        if item==preserve:
                            assert row.play_count==2 and row.like_count==10 and row.fetched_at=="previous"
                        else:
                            assert row.play_count==73
                        assert row.account_id==3 and row.platform=="kuaishou"
                    else:
                        assert row["item_id"]==item and row["play_count"]==73
                assert ret["reader_result_ms"]>landmarks["guard_return"]
                expected_keys={"reader_result_ms"}
                if expected_items:
                    expected_keys.add("source_db_committed_ms")
                    db.commit.assert_called_once()
                    assert ret["reader_result_ms"]<landmarks["db_commit"]<ret["source_db_committed_ms"]
                    if platform=="kuaishou":
                        expected_keys.add("first_verified_page_ms")
                        assert ret["first_verified_page_ms"]<landmarks["guard_return"]
                        if clicks:
                            assert (ret["first_verified_page_ms"]>clicks[0])==late_anchor
                else:
                    assert ret["empty"]
                    db.commit.assert_not_called()
                assert keys==expected_keys
                assert all(type(ret[k]) is int and ret[k] in timeline for k in keys)
        assert len(clicks)==(len(pages) if expected_clicks is None else expected_clicks)
        ns["fetch_ks_self_profile"].assert_not_awaited()
        ns["fetch_ks_videos"].assert_not_awaited()
        if expected=="ks_manager_owner_saved" or guarded_result is not None:
            assert not opened
            return 0
        assert opened==[MANAGER],opened
        FakePage.close.assert_awaited_once()
        assert reader.fetch_ks_creator_profile.await_count<=1
        return reader.fetch_ks_creator_profile.await_count

    assert _kind("https://cp.kuaishou.com.invalid/rest/cp/works/list")==""
    assert _kind("https://cp.kuaishou.com/rest/cp/works/recommend/list")==""
    anonymous=ManagerFeed(uid,uid)
    anonymous.existing={"work1"}
    anonymous.consume("list",{"result":1,"data":{"list":[
        {"photoId":"work1","caption":"fixture","photoViewCount":"73"},
        {"photoId":"work2","caption":"unknown","photoViewCount":99},
        {"photoId":"work1","caption":"wrong","eid":"3xother","photoViewCount":150}]}})
    assert anonymous.works()==[{"item_id":"work1","desc":"fixture","play_count":73}]
    cp_list="/rest/cp/works/v2/video/pc/photo/list"
    cp_good=(cp_list,200,{"result":1,"data":{"photoList":[{"photoId":"work1","caption":"fixture","playCount":73}]}})
    cp_profile=("/rest/cp/user/info",200,{"result":1,"data":{"userId":123,"eid":uid}})
    number=("/rest/cp/user/info",200,{"result":1,"data":{"userId":"123"}})
    numeric_rows=(cp_list,200,{"list":[{"photoId":"work1","authorId":123,"viewCount":73}]})
    nested=(cp_list,200,{"result":1,"data":{"pageData":{"records":cp_good[2]["data"]["photoList"]}}})
    assert asyncio.run(run([(cp_list,200,{"list":[]}),nested,cp_profile],uid))==0
    for incoming in ("123",uid,""):
        assert asyncio.run(run([cp_good,cp_profile],incoming,saved="123" if not incoming else ""))==0
    assert asyncio.run(run([number,cp_good],uid,saved="123"))==0
    assert asyncio.run(run([numeric_rows],uid,saved="123"))==0
    assert asyncio.run(run([cp_good],uid,profile=({"profile":{"user_id":uid}},"")))==1
    asyncio.run(run([cp_good,number],uid,expected="ks_manager_unlinked"))
    asyncio.run(run([numeric_rows],uid,expected="ks_manager_row_unlinked"))
    asyncio.run(run([cp_good],incoming="",expected="ks_manager_unidentified"))
    assert asyncio.run(run([cp_good],uid,saved="123",live=["123"]*3))==0
    asyncio.run(run([cp_good],uid,saved="123",live=["123","123","456"],expected="ks_manager_owner_session"))
    asyncio.run(run([cp_good,number],uid,saved="456",expected="ks_manager_owner_profile"))
    asyncio.run(run([cp_good,(cp_list,200,{"userId":456})],uid,saved="123",expected="ks_manager_owner_list"))
    asyncio.run(run([numeric_rows],uid,saved="456",expected="ks_manager_owner_row"))
    operator=(cp_list,200,{"list":[{"photoId":"work1","userId":789,"authorId":123,"playCount":73}]})
    assert asyncio.run(run([operator],uid,saved="123",live=["123"]*3))==0
    for key,code in (("principalId","principal"),("userId","user")):
        other=(cp_list,200,{"list":[{"photoId":"work1",key:789,"playCount":73}]})
        asyncio.run(run([other],uid,saved="123",live=["123"]*2,expected="ks_manager_conflict_"+code))
    historical=("3x123456789abcd","3x987654321abcd")
    covers=[{"photoId":100+i,"userId":789,"playCount":73,
             "coverUrl":"https://p2.a.yximgs.com/upic/example.jpg?clientCacheKey="+photo+suffix}
            for i,(photo,suffix) in enumerate(zip(historical,(".jpg","_ccc.jpg")))]
    newest={"photoId":"new","userId":789,"playCount":73}
    def replay(rows,history=historical,**options):
        return asyncio.run(run([(cp_list,200,{"list":rows})],uid,saved="123",history=history,**options))
    # A stable signed-in manager can include both a user number and a
    # public identifier alongside the work. Neither is saved as the author.
    paired=[dict(newest,photoId=key,encryptedUserId="3xoperator") for key in historical]
    paired_new=dict(newest,encryptedUserId="3xoperator")
    replay(paired+[paired_new],live=["123"]*3,stored=historical,
           expected_items=historical+("new",),background=True)
    replay([paired_new],pages=[[(cp_list,200,{"list":paired})]],live=["123"]*3,
           expected_items=("new",)+historical,stored=historical,late_anchor=True)
    replay([paired_new],pages=[[(cp_list,200,{"list":[dict(paired[0],authorId=456)]})]],
           live=["123"]*2,expected="ks_manager_owner_row")
    replay(paired+[dict(paired_new,encryptedUserId="3xother")],live=["123"]*2,
           expected="ks_manager_conflict_user")
    bound_pair=[dict(r,encryptedUserId=uid) for r in paired]
    for candidate in (newest,dict(newest,user={"eid":uid})):
        replay(bound_pair+[candidate],live=["123"]*2,expected="ks_manager_conflict_user")
    replay(paired,live=["123"]*3,late_profile=(cp_profile[0],200,{"userId":456}),
           expected="ks_manager_owner_profile")
    replay([dict(newest,authorId=123),{"photoId":"other","authorId":456,"photoStats":{"playCount":73}}],
           live=["123"]*2,expected="ks_manager_owner_row")
    replay([dict(newest,authorId=123),{"photoId":"empty"}],live=["123"]*3,expected="ks_manager_rows")
    direct=tuple("3x%013d"%i for i in range(26))
    # Match the observed shape, without replaying private account data.
    anchors=[dict(newest,photoId=key,encryptedUserId=uid) for key in direct]
    gaps=[dict(photoId="gap"+str(i),userId=789,encryptedUserId=uid) for i in range(4)]
    scheduled=dict(gaps[0],photoId="",publishStatus="SCHEDULED")
    replay([scheduled],history=direct,live=["123"]*3,expected_items=(),scheduled=1)
    replay([dict(scheduled,publishStatus={"text":"预约发布"})],history=direct,
           live=["123"]*3,expected_items=(),scheduled=1)
    scheduled_named=dict(scheduled,authorId=123,photoId="reserved",caption="pending")
    asyncio.run(run([cp_profile,(cp_list,200,{"list":[scheduled_named]})],uid,
                    expected_items=(),scheduled=1))
    import time
    from datetime import timezone
    future=datetime.fromtimestamp(time.time()+3600,timezone.utc).isoformat()
    from mediahub.ks_creator_works import _reservation_state, _work, _work_seconds
    from datetime import timedelta
    cover="https://p2.a.yximgs.com/upic/fixture.jpg"
    stamp=1704153600
    assert _work_seconds("2024-01-02T08:00:00+0800")==stamp
    from mediahub.ks_creator_works import _release_targets,_apply_releases
    undated=dict(item_id="fixture",desc="完整作品标题  #标签",play_count=73)
    candidates=_release_targets([undated],{"123":"fixture"})
    assert candidates==[dict(key="fixture",ids=["123","fixture"],title="完整作品标题#标签",plays="73",pair="")]
    release={("fixture","完整作品标题#标签"):{"2024-01-02 08:00"}}
    for conflict in ("scheduled","cancelled"):
        assert _apply_releases([undated],release,{"fixture":conflict})==(1,0)
    assert _apply_releases([undated,dict(undated,item_id="other")],release,{})==(0,0)
    from mediahub.ks_creator_works import _picker_caption
    newer=dict(undated,like_count=2,comment_count=1)
    older=dict(newer,item_id="other",play_count=125,like_count=3)
    known={"other":stamp-86400}
    same_title=[newer,older]
    assert not _picker_caption(newer,same_title,known)
    assert not _release_targets(same_title,{})
    assert not _release_targets([newer,dict(older,like_count=2)],{},known)
    assert not _release_targets([newer,dict(older,play_count=73)],{},known)
    assert not _release_targets(same_title,{"other":"fixture"},known)
    candidate,=_release_targets(same_title,{},known)
    assert candidate["key"]=="fixture" and candidate["peer"]["minute"]=="2024-01-01 08:00"
    assert _apply_releases(same_title,release,{"fixture":"scheduled"},known)==(1,0)
    assert _apply_releases(same_title,release,{},{"other":stamp+33})==(1,0)
    assert _apply_releases(same_title,release,{},known)==(1,1)
    assert newer["create_time"]==stamp and not older.get("create_time")
    assert _picker_caption(newer,same_title,known)=="完整作品标题#标签"
    assert not _picker_caption(newer,same_title,{"other":stamp+30})
    for stamps in ({future},{"2024-01-02 08:00","2024-01-02 09:00"},{"invalid"}):
        assert _apply_releases([undated],{next(iter(release)):stamps},{})==(1,0)
    states={}
    assert _apply_releases([undated],release,states)==(1,1)
    assert undated["create_time"]==stamp and states=={"fixture":"published"}
    assert _apply_releases([undated],release,states)==(0,0)
    meta=dict(photoId=direct[0],publishedAt=stamp*1000,coverUrls=[{"url":cover}],playCount=73)
    recovered_row=dict(anchors[0],dataInfo=meta)
    replay([recovered_row]+anchors[1:],history=direct,stored=direct,live=["123"]*3,
           expected_items=direct,metadata={direct[0]:(stamp,cover)})
    replay([dict(anchors[0],dataInfo=dict(meta,authorId=456))]+anchors[1:],
           history=direct,live=["123"]*2,expected="ks_manager_owner_row")
    replay([dict(anchors[0],dataInfo=dict(meta,publishedAt=future))]+anchors[1:],
           history=direct,stored=direct[1:],live=["123"]*3,expected_items=direct[1:],scheduled=1)
    assert _work(dict(photoId="A",title="own",dataInfo=meta))=={"item_id":"A","desc":"own"}
    nodate=_work(dict(photoId="A",title="own",photoData=dict(photoId="A",timestamp=stamp,playCount=73)))
    assert nodate["play_count"]==73 and "create_time" not in nodate
    assert _work(dict(newest,coverUrl="--",photoCoverUrl=cover))["cover_url"]==cover
    assert _work(dict(newest,webpCoverUrl=cover))["cover_url"]==cover
    assert "cover_url" not in _work(dict(newest,coverUrls=[{"url":"https://u:p@invalid/"}]))
    early_row=dict(newest,publishStatus="已发布",publishedAt=stamp,publishTime=future)
    assert _work(early_row)["create_time"]==stamp
    assert "create_time" not in _work(dict(early_row,publishTime=stamp-1))
    cst=timezone(timedelta(hours=8))
    when=datetime.fromtimestamp(time.time()+3600,cst).strftime("%Y年%m月%d日 %H:%M")
    label=f"将于 {when} 发布"
    assert _reservation_state([{"publishStatus":{"desc":label}}],False)=="scheduled"
    assert _reservation_state([{"statusText":"预约发布时间："+when}],False)=="scheduled"
    assert _reservation_state([{"statusText":label,"publishStatus":"published"}],False)=="published"
    assert _reservation_state([{"statusText":"取消预约 "+label}],False)=="unconfirmed_status"
    assert _reservation_state([{"statusText":"定时发布：2001-01-02 15:30"}],False)=="unconfirmed_status"
    assert _reservation_state([{"status":7,"caption":label}],False)=="unconfirmed_status_code"
    assert _reservation_state([{"status":"已取消预约","scheduledAt":future}],True)=="cancelled"
    asyncio.run(run([cp_profile,(cp_list,200,{"list":[scheduled_named,scheduled_named]})],uid,
                    expected_items=(),scheduled=1))
    nested=dict(gaps[0],photoId="",publish_info={"schedule_info":{"scheduled_at":future}})
    timed_text=dict(gaps[1],photoId="",photo_info={"publishStatusText":"预约待发布"})
    replay(anchors+[nested,timed_text],history=direct,stored=direct,live=["123"]*3,
           expected_items=direct,scheduled=2)
    foreign=dict(nested,publish_info={"schedule_info":{"scheduled_at":future,"authorId":456}})
    replay(anchors+[foreign],history=direct,live=["123"]*2,expected="ks_manager_owner_row")
    already_published=dict(anchors[0],publishInfo={"publish_status_text":"已发布",
                           "scheduleInfo":{"scheduledAt":future}})
    replay([already_published]+anchors[1:],history=direct,stored=direct,live=["123"]*3,expected_items=direct)
    hidden="private-customer-marker"
    unknown=[dict(gaps[0],photoId="",statusText=hidden),
             dict(gaps[1],photoId="",schedule_info={"scheduled_at":future.split("+")[0]}),
             dict(gaps[2],photoId="",is_scheduled=True),dict(gaps[3],photoId="")]
    with patch("mediahub.ks_creator_works.logging.getLogger") as logger:
        replay(anchors+unknown,history=direct,stored=direct,live=["123"]*3,expected_items=direct,omitted=4)
    partial=next(args[0]%args[1:] for args,_ in logger.return_value.warning.call_args_list
                 if args and "KS creator partial" in args[0])
    assert hidden not in partial and all(f"'{signal}': 1" in partial for signal in
           ("unconfirmed_status","unconfirmed_time","unconfirmed_flag","no_marker")),partial
    early=dict(anchors[0],publishStatus="PUBLISHED",scheduledPublishTime=int(time.time())+3600)
    replay([early]+anchors[1:],history=direct,stored=direct,live=["123"]*3,expected_items=direct)
    replay(anchors+[scheduled],history=direct,stored=direct,live=["123"]*3,
           expected_items=direct,scheduled=1)
    replay(anchors+[dict(scheduled,authorId=456)],history=direct,live=["123"]*2,expected="ks_manager_owner_row")
    replay(anchors+[dict(scheduled,publishStatus="unknown")],history=direct,stored=direct,
           live=["123"]*3,expected_items=direct,omitted=1)
    recovered=[dict(v,video_info={"photo_stats":{"photo_view_count":73}}) for v in gaps]
    replay(anchors+recovered,history=direct,stored=direct,live=["123"]*3,
           expected_items=direct+tuple(v["photoId"] for v in gaps))
    replay(anchors+[dict(gaps[0],photo_info={"author_info":{"id":456},"play_count":73})],
           history=direct,live=["123"]*2,expected="ks_manager_owner_row")
    for nested in ({"author_id":456},{"id":123,"userId":123,"author_id":456},
                   {"encrypted_author_id":"3xother","author_eid":uid}):
        replay([dict(photoId="clash",userId=123,video_info={"author_info":nested,
                "photo_stats":{"photo_view_count":73}})],history=direct,
               live=["123"]*2,expected="ks_manager_owner_row")
    with patch("mediahub.ks_creator_works.logging.getLogger") as log:
        replay(anchors+recovered[:2]+[gaps[2],dict(gaps[3],playCount="--")],
               history=direct,stored=direct,live=["123"]*3,omitted=2,
               expected_items=direct+tuple(v["photoId"] for v in gaps[:2]))
        assert any("id_only=1 other_fields=1 parsed_outside_history=2" in (args[0]%args[1:])
                   for args,_ in log.return_value.warning.call_args_list if args and "KS creator partial" in args[0])
    replay(anchors+gaps,history=direct,stored=direct,live=["123"]*3,
           expected_items=direct,background=True,omitted=4)
    replay(anchors+gaps,pages=[[(cp_list,200,{"list":[dict(v,photo={},videoInfo={"photoStats":{"playCount":73}}) for v in gaps]})]],
           history=direct,stored=direct,live=["123"]*3,expected_items=direct+tuple(v["photoId"] for v in gaps))
    replay(anchors+gaps+[dict(gaps[0],authorId=456)],history=direct,live=["123"]*2,expected="ks_manager_owner_row")
    replay(anchors+gaps,history=direct,live=["123","123","456"],expected="ks_manager_owner_session")
    replay(anchors+[dict(gaps[0],photoId=direct[0])],history=direct,stored=direct,
           live=["123"]*3,expected_items=direct)
    replay(anchors,pages=[[(cp_list,200,{"list":gaps})]],history=direct,stored=direct,
           live=["123"]*3,expected_items=direct,omitted=4)
    replay(anchors+[dict(authorId=123,photoInfo={"photoStats":{"playCount":73}})],
           history=direct,stored=direct,live=["123"]*3,expected_items=direct,omitted=1,preserve=direct[0])
    replay([dict(authorId=123,photo={"id":direct[0]},videoInfo={"photoId":"newB","playCount":73})],
           history=direct,live=["123"]*2,expected="ks_manager_photo_link")
    mixed=[dict(newest,photoId=key,userId=500+i) for i,key in enumerate(direct)]
    replay(mixed,history=direct,stored=direct,live=["123"]*3,expected_items=direct)
    mixed_bound=[dict(v,encryptedUserId=uid) for v in mixed]
    replay(mixed_bound+gaps,history=direct,stored=direct,live=["123"]*3,expected_items=direct,omitted=4)
    replay(mixed+[newest],history=direct,live=["123"]*2,expected="ks_manager_conflict_user")
    replay(mixed,history=direct,live=["123","123","456"],expected="ks_manager_owner_session")
    replay([dict(newest,photoId=100+i,userId=500+i) for i in range(2)],
           history=("100","101"),stored=("100","101"),live=["123"]*3,expected_items=("100","101"))
    mixed_owner=[dict(newest,authorId=uid),dict(newest,photoId="unlinked")]
    asyncio.run(run([(cp_list,200,{"list":mixed_owner})],uid,expected="ks_manager_row_unlinked"))
    replay(covers+[newest],live=["123"]*3,expected_items=historical+("new",))
    replay([dict(r,authorId=123) for r in covers]+[newest],live=["123"]*3,
           expected_items=historical+("new",))
    replay(covers+[newest],live=["123"]*2,history=historical[:1],expected="ks_manager_photo_link")
    replay(covers+[newest],live=["123","123","456"],expected="ks_manager_owner_session")
    replay(covers+[dict(newest,authorId=456)],live=["123"]*2,expected="ks_manager_owner_row")
    replay(covers+[dict(newest,userId=999)],live=["123"]*2,expected="ks_manager_conflict_user")
    replay(covers,expected="ks_manager_photo_link")
    session_list=(cp_list,200,{"list":covers+[newest]})
    asyncio.run(run([cp_profile,session_list],uid,history=historical,
                    live=["123"]*3,expected_items=historical+("new",)))
    asyncio.run(run([cp_profile,session_list],uid,history=historical,
                    live=["123","123","456"],expected="ks_manager_owner_session"))
    asyncio.run(run([session_list],uid,history=historical,
                    live=["123"]*3,expected="ks_manager_photo_link"))
    replay(covers[:1],live=["123"]*2,expected="ks_manager_photo_link")
    for conflicting_row in (dict(covers[1],photoId=100),dict(covers[0],photoId=102),
                            dict(covers[0],encryptedPhotoId="another")):
        replay(covers+[conflicting_row],live=["123"]*2,expected="ks_manager_photo_link")
        replay(covers,pages=[[(cp_list,200,{"list":[conflicting_row]})]],live=["123"]*2,
               expected="ks_manager_photo_link")
    scoped=(cp_list,200,{"list":[{"photoID":"work1","eid":"3xvideo","authorId":123,"viewCount":73}]})
    assert asyncio.run(run([scoped],uid,saved="123"))==0
    asyncio.run(run([cp_good,cp_profile],"3xother",expected="ks_manager_owner_profile"))
    asyncio.run(run([cp_good],"123",saved="456",expected="ks_manager_owner_saved"))
    asyncio.run(run([cp_good],route="/login",expected="ks_manager_login"))
    for status,expected in ((401,"ks_manager_login"),(403,"ks_feed_forbidden"),(429,"rate_limit")):
        asyncio.run(run([cp_good,cp_profile,(cp_list,status,{})],expected=expected))
    for msg,expected in (("需登录","ks_manager_login"),("安全验证","ks_feed_forbidden"),("频繁","rate_limit")):
        asyncio.run(run([(cp_list,200,{"result":109,"message":msg})],expected=expected))
    first=[cp_good,cp_profile]
    def work_page(item_id, author=123):
        return (cp_list,200,{"list":[{"photoId":item_id,"authorId":author,"playCount":73}]})
    second=work_page("work2")
    empty=(cp_list,200,{"data":{"photoList":[]}})
    unknown=(cp_list,200,{"data":{"other":[{"photoId":"ignored"}]}})
    unreadable=(cp_list,200,ValueError("invalid fixture JSON"))
    server_error=(cp_list,503,{})
    too_many=(cp_list,200,{"list":[{"photoId":"ignored"}]*201})
    conflicting=(cp_list,200,{"list":cp_good[2]["data"]["photoList"],"photos":second[2]["list"]})
    root_conflict=(cp_list,200,{"data":second[2]["list"],"list":cp_good[2]["data"]["photoList"]})
    asyncio.run(run(first,uid,pages=[[second]],expected_items=("work1","work2")))
    asyncio.run(run(first,uid,pages=[[empty]]))
    asyncio.run(run(first,uid,pages=[[empty],[second]],expected_items=("work1","work2")))
    asyncio.run(run(first,uid,pages=[[empty],[server_error]],expected="ks_feed_server",background=True))
    asyncio.run(run(first,uid,pages=[[empty]]*20,expected="ks_manager_page_limit",expected_clicks=19))
    asyncio.run(run(first,uid,pages=[[second]],expected_items=("work1","work2"),background=True))
    asyncio.run(run(first,uid,pages=[[server_error]],expected="ks_feed_server",background=True))
    asyncio.run(run([server_error],uid,expected="ks_feed_server",background=True))
    asyncio.run(run(first,uid,background=True,fail_commit=True,expected="commit fixture"))
    asyncio.run(run([],platform="channels",guarded_result=([],"empty_confirmed"),
                    expected_items=(),background=True))
    asyncio.run(run([],platform="channels",guarded_result=([],"risk_deferred:fixture"),
                    expected_items=(),background=True))
    asyncio.run(run([],platform="channels",guarded_result=([{"item_id":"work1","play_count":73}],""),
                    background=True))
    # An empty placeholder does not close the page before its populated response.
    asyncio.run(run(first,uid,pages=[[empty,second]],expected_items=("work1","work2")))
    for batch,reason in (([],"ks_manager_absent"),([server_error],"ks_feed_server"),
            ([(cp_list,400,{})],"ks_feed_rejected"),([unreadable],"ks_manager_unreadable"),
            ([empty,unreadable],"ks_manager_unreadable"),([empty,unknown],"ks_manager_shape"),
            ([(cp_list,200,[])],"ks_manager_shape"),([too_many],"ks_manager_oversize"),
            ([conflicting],"ks_manager_ambiguous"),([root_conflict],"ks_manager_ambiguous"),
            ([(cp_list,401,{})],"ks_manager_login"),
            ([(cp_list,403,{})],"ks_feed_forbidden"),([(cp_list,429,{})],"rate_limit")):
        asyncio.run(run(batch,uid,expected=reason))
        asyncio.run(run(first,uid,pages=[batch],expected=reason))
    asyncio.run(run(first,uid,pages=[[work_page("foreign",456)]],expected="ks_manager_owner_row"))
    asyncio.run(run(first,uid,pages=[[]],delayed_from_first=second,expected="ks_manager_absent"))
    asyncio.run(run(first,uid,pages=[[second]],delayed_from_first=work_page("foreign",456),
                    expected="ks_manager_owner_row"))
    asyncio.run(run(first,uid,pages=[[second]],delayed_from_first=cp_good,expected_items=("work1","work2")))
    asyncio.run(run(first,uid,pages=[[cp_good]],expected="ks_manager_page_repeat"))
    asyncio.run(run(first,uid,pages=[[cp_good],[second]],expected="ks_manager_page_repeat",expected_clicks=1))
    capped=[[work_page("work"+str(i))] for i in range(2,22)]
    asyncio.run(run(first,uid,pages=capped,expected="ks_manager_page_limit",expected_clicks=19))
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
