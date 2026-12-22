"""Verify XHS statistics repairs against the exact pinned CreatorHub checkout."""
import ast
from pathlib import Path
import tempfile

from mediahub.xhs_stats_patch import PATCHES, MANAGER_TRAFFIC_EDITS, transform, repair_xhs_stats

def main(root):
    root=Path(root)
    for relative,(expected,edits) in PATCHES.items():
        raw=(root/relative).read_bytes()
        changed,status=transform(relative,raw)
        assert status=="applied",(relative,status)
        compile(changed,relative,"exec")
        assert transform(relative,changed)==(None,"already_fixed"),relative
        assert transform(relative,raw+b"\n# unrecognized local edit\n")==(
            None,"skipped_unrecognized_source"),relative
        # Some v1 replacements are intentionally further edited by the upgrade.
        old = raw
        for before, after in edits:
            assert old.count(before.encode()) == 1
            old = old.replace(before.encode(), after.encode(), 1)
        upgraded, state = transform(relative, old)
        assert (upgraded == changed and state == "applied") or (old == changed and state == "already_fixed"), relative
        assert transform(relative, changed+b"\n# local edit\n") == (None,"skipped_unrecognized_source"), relative
        crlf = raw.replace(b"\n", b"\r\n")
        assert transform(relative, crlf) == (changed.replace(b"\n", b"\r\n"), "applied"), relative

    extract=(root/"app/platforms/xhs/extract.py").read_bytes()
    tree=ast.parse(extract)
    names={"_first","_num","_interaction","parse_self_user"}
    selected=[node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in names]
    assert {node.name for node in selected}==names
    ns={}
    exec(compile(ast.Module(body=selected,type_ignores=[]),"<xhs-parser>","exec"),ns)
    parsed=ns["parse_self_user"]({"fans_count":"1.2万","noteCount":"38",
        "user_id":"fixture-user","nickname":"Fixture"})
    assert parsed["follower_count"]==12000,parsed
    assert parsed["aweme_count"]==38,parsed

    fetcher=(root/"app/browser/xhs_fetcher.py").read_bytes()
    changed=transform("app/browser/xhs_fetcher.py",fetcher)[0]
    assert b'"fans_count"' in changed and b'"note_count"' in changed
    profile=(root/"app/services/account_profiles.py").read_bytes()
    changed=profile
    assert b"work_health_stat_snapshots" in changed and b"AccountStatSnapshot" in changed
    works=(root/"app/api/account_works.py").read_bytes()
    changed=transform("app/api/account_works.py",works)[0]
    assert b"read_xhs_own_works" in changed and b"fetch_creator_published" in changed
    assert b"previously enriched count" in changed
    health=(root/"app/engine/health_probes.py").read_bytes()
    changed=transform("app/engine/health_probes.py",health)[0]
    assert b"enriched daily traffic snapshot" in changed
    assert b"AccountWork.platform == platform" in changed
    works=transform("app/api/account_works.py",(root/"app/api/account_works.py").read_bytes())[0]
    assert b'acc_row.follower_count = xhs_author_stats["follower_count"]' in works
    hub=transform("app/browser/hub_works.py",(root/"app/browser/hub_works.py").read_bytes())[0]
    assert b"own_profile_metrics(_author, uid)" in hub
    fetcher=transform("app/browser/xhs_fetcher.py",(root/"app/browser/xhs_fetcher.py").read_bytes())[0]
    assert b"await collect_creator_pages(page, responses, on_response, collected, visible_reader=read_visible_creator_metrics)" in fetcher
    assert b"await probe_creator_note_detail(page, collected, account_id=identity.account_id)" in fetcher
    assert b"await read_manager_traffic(page, identity.account_id, own_note_ids," in fetcher
    # Installed 0.1.697 already contains every pre-manager transformation.
    # Ensure the new read is installed once, not silently skipped as unknown.
    relative="app/browser/xhs_fetcher.py"
    previous=fetcher
    for before,after in reversed(MANAGER_TRAFFIC_EDITS[relative]):
        assert previous.count(after.encode())==1
        previous=previous.replace(after.encode(),before.encode(),1)
    assert transform(relative,previous)==(fetcher,"applied")
    assert transform(relative,previous+b"\n# local edit\n")== (None,"skipped_unrecognized_source")

    ks=transform("app/browser/ks_fetcher.py",(root/"app/browser/ks_fetcher.py").read_bytes())[0]
    assert b"it = normalize_ks_feed(it)" in ks
    assert b"feed = normalize_ks_feed(feed)" in ks
    assert b"empty_feed:" in ks
    assert b"feed = normalize_ks_feed(feed)" in hub
    # Execute the repaired native Douyin branch without importing the
    # upstream runtime or making network requests.
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from contextlib import asynccontextmanager
    # Exercise the actual async response queue and transformed fetcher without
    # a real site, browser profile or network. The native response arrives
    # during page navigation, before .wait() starts.
    names={"fetch_creator_published","_visible_page_scope","_scoped_media_block","_ResponseInbox","_xhs_page_failure"}
    selected=[n for n in ast.parse(fetcher).body if getattr(n,"name",None) in names]
    assert {n.name for n in selected}==names
    namespace={"asyncio":asyncio,"asynccontextmanager":asynccontextmanager}
    exec("from __future__ import annotations\n"+ast.unparse(ast.Module(body=selected,type_ignores=[])),namespace)

    async def creator_read(endpoint):
        from mediahub.xhs_stats_patch import read_xhs_own_works
        own,other="a"*24,"b"*24
        page=Mock()
        page.get_by_text.return_value.first.is_visible=AsyncMock(return_value=False)
        page.locator.return_value.inner_text=AsyncMock(return_value="笔记管理")
        page.get_by_role.return_value.first.is_visible=AsyncMock(return_value=False)
        page.evaluate=AsyncMock(return_value=[])
        async def navigate(url,**kwargs):
            page.url=url
            assert page.on.call_count==1
            event,callback=page.on.call_args.args
            assert event=="response"
            callback(SimpleNamespace(url="https://creator.xiaohongshu.com"+endpoint,
                status=200,json=AsyncMock(return_value={"data":{"notes":[{"id":own,"videoPlayCount":0},
                                                                            {"id":other,"videoPlayCount":42}]}})))
        page.goto=AsyncMock(side_effect=navigate)
        @asynccontextmanager
        async def visible_page(identity,**kwargs):
            yield page
        observed,diagnostic={},{}
        rows,error,used=await read_xhs_own_works(AsyncMock(return_value=([{"item_id":own}],"")),
            namespace["fetch_creator_published"],SimpleNamespace(visible_page=visible_page),
            SimpleNamespace(account_id=5),creator_login=False,observations=observed,diagnostics=diagnostic)
        assert used and not error and len(rows)==1
        assert list(observed)==[own] and observed[own][1]=={"plays":0}
        assert diagnostic["list_status"]=="matched" and diagnostic["matched_notes"]==1
        page.goto.assert_awaited_once()
    # Exercise the pinned client's current manager route as well as its legacy route.
    client=(root/"app/platforms/xhs/creator_api.py").read_text(encoding="utf-8")
    for endpoint in ("/api/galaxy/creator/note/user/posted", "/api/galaxy/v2/creator/note/user/posted"):
        assert endpoint in client
        asyncio.run(creator_read(endpoint+"?tab=0&page=0"))

    dy_path="app/browser/fetcher.py"
    dy=transform(dy_path,(root/dy_path).read_bytes())[0]
    from mediahub.xhs_stats_patch import DY_RECEIPT_EDITS
    previous=dy
    for before,after in reversed(DY_RECEIPT_EDITS):
        assert previous.count(after.encode())==1
        previous=previous.replace(after.encode(),before.encode(),1)
    assert transform(dy_path,previous)==(dy,"applied")
    assert transform(dy_path,previous+b"\n# local change\n")== (None,"skipped_unrecognized_source")
    fetch=next(n for n in ast.parse(dy).body if getattr(n,"name","")=="fetch_comments")
    from urllib.parse import urlsplit
    ns=dict(urlsplit=urlsplit,COMMENT_API="aweme/v1/web/comment/list",
            human_wait=AsyncMock(),_douyin_scroll_box=AsyncMock(),_FIND_COMMENT_SCROLL_BOX_JS="")
    exec("from __future__ import annotations\n"+ast.unparse(fetch),ns)
    async def read_comments(data,query="aweme_id=123",status=200,*,respond=True,decode_error=False):
        page=Mock(close=AsyncMock())
        async def goto(*args,**kwargs):
            if respond:
                decoder=AsyncMock(side_effect=ValueError("private value")) if decode_error else AsyncMock(return_value=data)
                await page.on.call_args.args[1](Mock(url="https://www.douyin.com/aweme/v1/web/comment/list/?"+query,
                                                      status=status,json=decoder))
        page.goto=goto
        return await ns["fetch_comments"](Mock(new_page=AsyncMock(return_value=page)),None,"123",set())
    empty=dict(status_code=0,comments=[],total=0,has_more=0)
    assert asyncio.run(read_comments(empty))==([],"")
    nullable=dict(empty,comments=None)
    assert asyncio.run(read_comments(nullable))==([],"")
    for bad in (dict(nullable,total=1),dict(nullable,has_more=True),dict(nullable,aweme_id="999"),
                dict(nullable,status_code=1),dict(nullable,total=False)):
        assert asyncio.run(read_comments(bad))[1]
    assert asyncio.run(read_comments(nullable,"aweme_id=123&cursor=1"))[1]
    for wrong in ("aweme_id=456","aweme_id=123&cursor=20","aweme_id=123&aweme_id=456",""):
        assert asyncio.run(read_comments(empty,wrong))[1]
    for key in empty:
        assert asyncio.run(read_comments({k:v for k,v in empty.items() if k!=key}))[1]
    for data,options,reason in (
        (empty,{"respond":False},"no_response"),(empty,{"query":"item_id=private-work"},"scope_mismatch"),
        (empty,{"status":503},"http_error"),(None,{"decode_error":True},"decode_failed"),
        ({"comments":"private text"},{},"shape_invalid"),(dict(empty,status_code=5),{},"business_rejected"),
        (dict(empty,has_more=1),{},"unverified_empty"),
    ):
        assert asyncio.run(read_comments(data,**options))==([],"未拦截到评论("+reason+")")
    assert asyncio.run(read_comments(empty,status=429))[1].startswith("risk_http:")
    good=dict(cid="c",aweme_id="123")
    assert asyncio.run(read_comments(dict(empty,comments=[good,dict(cid="b",aweme_id="456")])))==([good],"")
    assert asyncio.run(read_comments(dict(empty,comments=[good]),"item_id=123"))==([good],"")
    assert asyncio.run(read_comments(empty,"aweme_id=123&item_id=456"))[1]
    assert asyncio.run(read_comments(dict(empty,comments=[dict(good,item_id="456")] )))[1]
    async def closed_comments(route,number=1,safe=True,decoration=False):
        page=Mock(close=AsyncMock(),goto=AsyncMock(),url=route)
        panel=Mock(count=AsyncMock(return_value=0))
        trigger=Mock(count=AsyncMock(return_value=number))
        trigger.first.evaluate=AsyncMock(return_value=safe)
        trigger.evaluate_all=AsyncMock(return_value=decoration)
        trigger.and_.return_value=trigger.first
        def locate(selector):
            return trigger if "feed-comment-icon" in selector else panel
        page.locator.side_effect=locate
        async def expand(**kwargs):
            await page.on.call_args.args[1](Mock(url="https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id=123",
                status=200,json=AsyncMock(return_value=dict(status_code=0,comments=[good]))))
        trigger.first.click=AsyncMock(side_effect=expand)
        result=await ns["fetch_comments"](Mock(new_page=AsyncMock(return_value=page)),None,"123",set(),max_scrolls=1)
        return result,trigger.first.click.await_count
    route="https://www.douyin.com/video/123"
    assert asyncio.run(closed_comments(route))==(([good],""),1)
    assert asyncio.run(closed_comments(route,2,decoration=True))==(([good],""),1)
    for args in ((route,2),(route,1,False),(route+"4",),("https://other.invalid/video/123",)):
        assert asyncio.run(closed_comments(*args))[1]==0
    async def delayed_comments():
        page=Mock(close=AsyncMock())
        async def decode():
            await asyncio.sleep(.025)
            assert not page.close.called
            return dict(status_code=0,comments=[good])
        async def goto(*args,**kwargs):
            response=Mock(url="https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id=123",
                          status=200,json=decode)
            asyncio.create_task(page.on.call_args.args[1](response))
        page.goto=goto
        return await ns["fetch_comments"](Mock(new_page=AsyncMock(return_value=page)),None,"123",set(),max_scrolls=0)
    assert asyncio.run(delayed_comments())==([good],"")
    async def lazy_comments(route):
        page=Mock(close=AsyncMock())
        panel=page.locator.return_value.first
        panel.wait_for=AsyncMock()
        async def reveal(**kwargs):
            await page.on.call_args.args[1](Mock(url="https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id=123",
                                                  status=200,json=AsyncMock(return_value=dict(status_code=0,comments=[good]))))
        panel.scroll_into_view_if_needed=AsyncMock(side_effect=reveal)
        page.goto=AsyncMock()
        page.url=route
        return await ns["fetch_comments"](Mock(new_page=AsyncMock(return_value=page)),None,"123",set())
    assert asyncio.run(lazy_comments("https://www.douyin.com/video/123"))==([good],"")
    for url in ("https://www.douyin.com/video/456","https://other.invalid/video/123"):
        assert asyncio.run(lazy_comments(url))[1]
    work_sync=transform("app/engine/work_sync.py",(root/"app/engine/work_sync.py").read_bytes())[0]
    tree=ast.parse(work_sync)
    method=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=="_sync_work_comments_locked")
    douyin=next(n for n in ast.walk(method) if isinstance(n,ast.If)
        and ast.unparse(n.test)=="platform == 'douyin'")
    assert not any(isinstance(n,ast.Name) and n.id=="cli_used" for stmt in douyin.body for n in ast.walk(stmt))
    assert work_sync.count(b"CommentRecord.platform == platform")>=2
    assert b"await read_own_comments(" in work_sync
    assert b"hard_categories={RiskCategory.RISK, RiskCategory.AUTH, RiskCategory.NETWORK}" in work_sync
    async def exercise(mode,api_error,raw):
        @asynccontextmanager
        async def session():
            yield
        client=SimpleNamespace(last_error=api_error,fetch_all_comments=AsyncMock(return_value=raw),session_scope=session)
        browser=AsyncMock(return_value=([{"comment_id":"browser"}],""))
        ns={"DouyinClient":Mock(return_value=client),"dy_cookie_from_state":lambda state:"cookie",
            "fetch_comments":browser,"parse_comment":lambda c:c}
        src=ast.parse("async def run(self,dy_transport,state,ua,proxy,direct_environment,item_id,identity,known):\n    source = 'browser'\n    error = ''\n    configured_mode = 'browser'\n    return fresh, source")
        src.body[0].body[3:3]=douyin.body
        ast.fix_missing_locations(src)
        exec(compile(src,"<own-work-douyin>","exec"),ns)
        service=SimpleNamespace(browser=object(),cfg=SimpleNamespace(engine=SimpleNamespace(
            request_timeout_seconds=5,comment_max_scrolls=1,block_media_resources=True)))
        result=await ns["run"](service,{"configured_mode":mode,"effective_mode":mode},"state","ua","",{},"work",None,set())
        return result,browser.await_count
    assert asyncio.run(exercise("api","",[{"comment_id":"api"}]))==(([{"comment_id":"api"}],"api"),0)
    assert asyncio.run(exercise("hybrid","",[]))==(([],"api"),0)
    assert asyncio.run(exercise("hybrid","network",[]))==(([{"comment_id":"browser"}],"browser_fallback"),1)
    assert asyncio.run(exercise("browser","",[]))==(([{"comment_id":"browser"}],"browser"),1)

    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        for relative in PATCHES:
            target=base/relative
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes((root/relative).read_bytes())
        results=repair_xhs_stats(base)
        assert all(value=="applied" for value in results.values()),results
        again=repair_xhs_stats(base)
        assert all(value=="already_fixed" for value in again.values()),again
    from check_ks_work_feed import verify as verify_ks_works
    verify_ks_works(root)
    print("CreatorHub XHS follower parsing, daily snapshots and Creator Center traffic enrichment verified")

if __name__=="__main__":
    import sys
    main(sys.argv[1])
