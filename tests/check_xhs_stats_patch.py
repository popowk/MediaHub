"""Verify XHS statistics repairs against the exact pinned CreatorHub checkout."""
from __future__ import annotations
import ast
from pathlib import Path
import tempfile

from mediahub.xhs_stats_patch import PATCHES, MANAGER_TRAFFIC_EDITS, transform, repair_xhs_stats

def check_douyin_root_lookahead():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from mediahub.douyin_comment_read import OwnWorkPages

    child=dict(cid="first-reply",aweme_id="work",reply_id="first",text="first",
               user={"nickname":"fixture"},create_time=1700000000)
    later=dict(child,cid="later-reply",reply_id="second",text="later")
    first=dict(cid="first",aweme_id="work",reply_comment_total=3,reply_comment=[child])
    second=dict(cid="second",aweme_id="work",reply_comment_total=1,reply_comment=[later])

    def read(second_rows=(),*,root_error="",detail_error="empty_body",root_pages=None,detail_pages=None,
             first_parent=0):
        calls=[]
        pages=root_pages if root_pages is not None else [[first],second_rows]
        class Transport:
            async def fetch_comments_page(self,work,cursor,count):
                assert work=="work" and count==20 and cursor%20==0
                calls.append(("root",cursor))
                self.last_error=root_error if cursor else ""
                index=cursor//20
                rows=pages[index]
                if isinstance(rows,BaseException):
                    raise rows
                return dict(status_code=0,comments=rows,has_more=int(index+1<len(pages)),cursor=cursor+20)
            async def fetch_replies_page(self,work,parent,cursor,count):
                assert work=="work" and count==20
                calls.append(("detail",parent,cursor))
                if detail_pages is not None:
                    response=detail_pages[parent,cursor]
                    self.last_error=response if isinstance(response,str) else ""
                    return {} if self.last_error else response
                self.last_error=detail_error
                return dict(status_code=0,comments=[child],has_more=0)
        class Reader(OwnWorkPages,Transport):
            pass
        pace=AsyncMock()
        delay=AsyncMock()
        pacing=SimpleNamespace(PagePacer=lambda _:SimpleNamespace(step=pace),jittered_sleep=delay)
        with patch.dict("sys.modules",{"app.pacing":pacing}),patch(
                "mediahub.douyin_comment_read.randrange",return_value=first_parent):
            rows,reason=asyncio.run(Reader().read_work("work"))
        assert len(calls)==len(set(calls)),calls
        assert pace.await_count==sum(call[0]=="root" for call in calls)
        assert delay.await_count==sum(call[0]=="detail" for call in calls)
        assert len(rows)==len({r["cid"] for r in rows})
        return {r["cid"] for r in rows},reason,calls

    requests=[("root",0),("root",20),("detail","first",0)]
    ids,error,calls=read([second])
    assert (ids,error,calls)==({"first","first-reply","second","later-reply"},"risk_empty_body",requests)
    ids,error,calls=read([first,second],detail_error="")
    assert (ids,error,calls)==({"first","first-reply","second","later-reply"},"reply_incomplete",requests)
    full=dict(first,reply_comment=[child,dict(child,cid="another"),dict(child,cid="last")])
    ids,error,calls=read([full,second])
    assert (ids,error,calls)==({"first","first-reply","another","last","second","later-reply"},"",requests[:2])
    count_only=dict(first)
    del count_only["reply_comment"]
    full_ids={"first","first-reply","another","last","second","later-reply"}
    three_roots=[("root",0),("root",20),("root",40)]
    ids,error,calls=read(root_pages=[[full],[second],[count_only]],detail_pages={})
    assert (ids,error,calls)==(full_ids,"",three_roots)
    ids,error,calls=read(root_pages=[[full],[second],[dict(count_only,reply_comment_total=4)]],
                         detail_pages={("first",0):"empty_body"})
    assert (ids,error,calls)==(full_ids,"risk_empty_body",three_roots+[("detail","first",0)])
    wrong_child=dict(child,reply_id="second")
    ids,error,calls=read([dict(second,reply_comment_total=2,reply_comment=[wrong_child,later])])
    assert (ids,error,calls)==({"first","second","later-reply"},"risk_empty_body",requests)
    ids,error,calls=read([dict(first,reply_comment=[dict(child,text="conflicting")]),second])
    assert (ids,error,calls)==({"first","second","later-reply"},"risk_empty_body",requests)
    # A spurious preview on page two must not erase page one's root.
    same_as_root=dict(later,cid="first")
    ids,error,calls=read([dict(second,reply_comment=[same_as_root,later])])
    assert (ids,error,calls)==({"first","first-reply","second","later-reply"},"risk_empty_body",requests)
    ids,error,calls=read([second],root_error="http_429")
    assert (ids,error,calls)==({"first","first-reply"},"risk_http_429",requests[:2])

    def page(*rows,more=False,cursor=0):
        return dict(status_code=0,comments=list(rows),has_more=int(more),cursor=cursor)

    only_root=[("root",0)]
    one_detail=only_root+[("detail","first",0)]
    liked=dict(child,digg_count=1)
    aliases=dict(first,reply_comment_total=1,reply_comment=[liked],reply_comments=[dict(liked,digg_count=2)])
    assert read(root_pages=[[aliases]],detail_pages={})==({"first","first-reply"},"",only_root)
    partial_aliases=dict(aliases,reply_comment_total=2)
    assert read(root_pages=[[partial_aliases]],detail_pages={("first",0):"empty_body"})==(
        {"first","first-reply"},"risk_empty_body",one_detail)
    for conflict in (dict(liked,reply_id="other"),dict(liked,text="changed"),dict(liked,aweme_id="other"),
                     dict(liked,user={"nickname":"another"})):
        rows=[[dict(aliases,reply_comments=[dict(conflict,digg_count=2)])]]
        assert read(root_pages=rows,detail_pages={("first",0):"empty_body"})==({"first"},"risk_empty_body",one_detail)

    no_preview=dict(first,reply_comment=[],reply_comment_total=1)
    shell=dict(cid="shell",aweme_id="work",reply_id="first")
    empty_fields=dict(shell,text=" ",create_time="0",user={"nickname":""},digg_count=1)
    for placeholder in (shell,empty_fields):
        assert read(root_pages=[[no_preview]],detail_pages={("first",0):page(placeholder)})==(
            {"first"},"reply_incomplete",one_detail)
    # A good sibling survives. A placeholder cannot certify coverage even
    # when the number of other valid records already matches the root count.
    assert read(root_pages=[[no_preview]],detail_pages={("first",0):page(child,shell)})==(
        {"first","first-reply"},"reply_incomplete",one_detail)
    assert read(root_pages=[[no_preview]],detail_pages={
        ("first",0):page(shell,more=True,cursor=7),("first",7):page(dict(child,cid="shell"))})==(
            {"first","shell"},"",one_detail+[("detail","first",7)])
    explicit_zero=dict(page(),total=0)
    for root in (dict(first,reply_comment_total=4),dict(aliases,reply_comment_has_more=1)):
        assert read(root_pages=[[root]],detail_pages={("first",0):explicit_zero})==(
            {"first","first-reply"},"reply_incomplete",one_detail)
    assert read(root_pages=[[no_preview]],detail_pages={("first",0):explicit_zero})==({"first"},"",one_detail)

    # Old two-page windows stopped on "first" before seeing pages 3 and 4.
    # Three parents need details. The third page already covers its own root.
    early=dict(first,reply_comment_total=2)
    large=dict(second,reply_comment_total=4)
    third_child=dict(child,cid="third-reply",reply_id="third")
    third=dict(second,cid="third",reply_comment=[third_child])
    last=dict(first,cid="last",reply_comment_total=1,reply_comment=[])
    pages=[[early],[large],[third],[early,last]]
    roots=[("root",20*i) for i in range(4)]
    accepted={"first","first-reply","second","later-reply","third","third-reply","last"}
    ids,error,calls=read(root_pages=pages,detail_pages={("first",0):"empty_body"},first_parent=1)
    assert (ids,error,calls)==(accepted,"risk_empty_body",roots+[("detail","first",0)])

    # All first detail pages get a turn before a deep parent gets page two.
    q1=dict(later,cid="q1")
    p1=dict(child,cid="p1")
    s1=dict(child,cid="s1",reply_id="last")
    details={("second",0):page(q1,more=True,cursor=7),("first",0):page(p1),("last",0):page(s1),
             ("second",7):page(dict(later,cid="q2"),dict(later,cid="q3"))}
    detail_calls=[("detail",p,c) for p,c in details]
    ids,error,calls=read(root_pages=pages,detail_pages=details)
    assert (ids,error,calls)==(accepted|{"q1","q2","q3","p1","s1"},"",roots+detail_calls)
    # The detail endpoint can name the thread via root_comment_id.
    # The parser must get a usable parent without altering the raw response.
    alternate=dict(p1,root_comment_id="first")
    del alternate["reply_id"]
    ids,error,calls=read(root_pages=[[early]],detail_pages={("first",0):page(alternate)})
    assert (ids,error,calls)==({"first","first-reply","p1"},"",[("root",0),("detail","first",0)])
    assert "reply_id" not in alternate
    missing=dict(alternate)
    del missing["aweme_id"]
    for other in (missing,dict(alternate,reply_id="0"),dict(alternate,parent_comment_id="other"),
                  dict(alternate,item_id="other"),dict(alternate,root_comment_id="other"),dict(alternate,text="")):
        ids,error,calls=read(root_pages=[[early]],detail_pages={("first",0):page(other)})
        assert (ids,error,calls)==({"first","first-reply"},"scope_mismatch",[("root",0),("detail","first",0)])
    details["first",0]="http_429"
    ids,error,calls=read(root_pages=pages,detail_pages=details)
    assert (ids,error,calls)==(accepted|{"q1"},"risk_http_429",roots+detail_calls[:2])
    ids,error,calls=read(root_pages=[*pages[:3],TimeoutError()],detail_pages={})
    assert (ids,error,calls)==(accepted-{"last"},"network:TimeoutError",roots)
    wrong=dict(later,cid="wrong",root_comment_id="different")
    ids,error,calls=read(root_pages=pages,detail_pages={("second",0):page(wrong)})
    assert (ids,error,calls)==(accepted,"scope_mismatch",roots+[("detail","second",0)])

    # At page 30 the remaining root cursor is never followed. Already
    # observed parents can still be read, and the result remains partial.
    many=[[dict(cid=str(i),aweme_id="work")] for i in range(29)]+[[early],[third]]
    ids,error,calls=read(root_pages=many,detail_pages={("first",0):page(p1)})
    assert error=="page_limit" and ids=={str(i) for i in range(29)}|{"first","first-reply","p1"}
    assert calls==[("root",20*i) for i in range(30)]+[("detail","first",0)]
    deep={("first",i):page(dict(child,cid=f"d{i}"),more=True,cursor=i+1) for i in range(12)}
    ids,error,calls=read(root_pages=[[early]],detail_pages=deep)
    assert error=="page_limit" and len(ids)==14 and len(calls)==13

def main(root):
    check_douyin_root_lookahead()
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
    # Exercise the pinned pagination loop itself. A rejected reply must stop
    # subsequent calls before they can clear last_error or replace root rows.
    import sys
    from unittest.mock import patch
    client_path="app/platforms/douyin/client.py"
    if (root/client_path).is_file():
        client_source=(root/client_path).read_bytes()
    else:
        # Actions uses a sparse checkout. Read the identical pinned blob.
        import subprocess
        client_source=subprocess.check_output(["git","-C",str(root),"show","HEAD:"+client_path])
    client_tree=ast.parse(client_source)
    native=next(n for n in ast.walk(client_tree) if isinstance(n,ast.AsyncFunctionDef)
                and n.name=="fetch_all_comments")
    native_ns={}
    exec("from __future__ import annotations\n"+ast.unparse(native),native_ns)

    async def exercise(mode,api_error,raw,*,reply_error="",known=(),status=0,detail=None,first_parent=0):
        replies=[]
        class Client:
            fetch_all_comments=native_ns["fetch_all_comments"]
            def __init__(self,*args,**kwargs):
                self.last_error=""
            @asynccontextmanager
            async def session_scope(self):
                yield
            async def fetch_comments_page(self,work,cursor,count):
                self.last_error=api_error
                return dict(status_code=status,comments=raw,total=len(raw),has_more="0")
            async def fetch_replies_page(self,work,parent,cursor,count):
                replies.append(parent)
                issue=reply_error.get(parent,"") if isinstance(reply_error,dict) else reply_error
                if issue=="timeout":
                    raise TimeoutError()
                self.last_error=issue
                return {} if issue else dict(status_code=0,has_more=0,
                    comments=[detail or dict(cid="reply",reply_id=parent,aweme_id=work,text="fixture reply",
                                             create_time=1700000000,user={"nickname":"fixture"})])
        browser=AsyncMock(return_value=([{"cid":"browser"}],""))
        ns={"DouyinClient":Client,"dy_cookie_from_state":lambda state:"cookie","repairable":set(),
            "account_id":1,"dy_revision":(0,""),
            "fetch_comments":browser,"parse_comment":(parser_ns["parse_comment"] if detail else lambda c:{"comment_id":c["cid"]})}
        src=ast.parse("async def run(self,dy_transport,state,ua,proxy,direct_environment,item_id,identity,known):\n    source = 'browser'\n    error = ''\n    configured_mode = 'browser'\n    partial = False\n    return fresh, source, partial, error")
        src.body[0].body[4:4]=douyin.body
        ast.fix_missing_locations(src)
        exec(compile(src,"<own-work-douyin>","exec"),ns)
        service=SimpleNamespace(browser=object(),cfg=SimpleNamespace(engine=SimpleNamespace(
            request_timeout_seconds=5,comment_max_scrolls=1,block_media_resources=True)))
        pacing=SimpleNamespace(PagePacer=lambda _:SimpleNamespace(step=AsyncMock()),jittered_sleep=AsyncMock())
        with patch.dict(sys.modules,{"app.pacing":pacing}),patch(
                "mediahub.douyin_comment_read.randrange",return_value=first_parent):
            result=await ns["run"](service,{"configured_mode":mode,"effective_mode":mode},"state","ua","",{},"work",None,set(known))
        return result,browser.await_count,replies

    assert asyncio.run(exercise("api","",[{"cid":"api"}]))==(([{"comment_id":"api"}],"api",False,""),0,[])
    assert asyncio.run(exercise("hybrid","",[]))==(([],"api",False,""),0,[])
    for mode,reason,source in (("hybrid","network","browser_fallback"),("browser","","browser")):
        assert asyncio.run(exercise(mode,reason,[]))==(([{"comment_id":"browser"}],source,False,""),1,[])
    roots=[dict(cid=cid,aweme_id="work",reply_comment_total=1) for cid in ("one","two")]
    import subprocess
    parser_path="app/platforms/douyin/extract.py"
    parser_src=((root/parser_path).read_bytes() if (root/parser_path).is_file() else
                subprocess.check_output(["git","-C",str(root),"show","HEAD:"+parser_path]))
    parser_ns={}
    functions=[node for node in ast.parse(parser_src).body if isinstance(node,ast.FunctionDef)
               and node.name in ("parse_comment","_first_value","_comment_ip_label")]
    exec("from __future__ import annotations\n"+ast.unparse(ast.Module(body=functions,type_ignores=[])),parser_ns)
    child=dict(cid="embedded",aweme_id="work",reply_id="one",text="inline",create_time=1700000000,
               user={"nickname":"fixture"})
    parsed=parser_ns["parse_comment"](child)
    assert parsed["text"]=="inline" and parsed["create_time"]==1700000000 and parsed["reply_to"]=="one"
    complete=dict(roots[0],reply_comment=[child])
    detail=dict(child,item_id="work",text="full detail")
    del detail["aweme_id"]
    result,opened,replies=asyncio.run(exercise("hybrid","",[dict(complete,reply_comment_total=2)],detail=detail))
    assert result[0][-1]["text"]=="full detail" and not opened and replies==["one"]
    assert result[2:]==(True,"douyin_api_comments:reply_incomplete")
    mixed=dict(complete,reply_comment_total=2,reply_comment=[child,dict(child,cid="blank",text="")])
    result,opened,replies=asyncio.run(exercise("hybrid","",[mixed],reply_error="empty_body"))
    assert result==([{"comment_id":"one"},{"comment_id":"embedded"}],"api",True,
                    "douyin_api_comments:risk_empty_body") and replies==["one"] and not opened
    verified=[{"comment_id":"one"},{"comment_id":"embedded"}]
    second=dict(child,cid="also-seen")
    for expected in (3,4):
        # Each call is a separate admitted read. After an empty reply page
        # no later parent or browser gets a request in that call.
        incomplete=dict(complete,reply_comment_total=expected)
        pair=[incomplete,roots[1]]
        for offset,order in ((0,["one"]),(1,["two","one"])):
            result,opened,replies=asyncio.run(exercise("hybrid","",pair,reply_error={"one":"empty_body"},
                                                        first_parent=offset))
            ids=[c["comment_id"] for c in result[0]]
            assert ids==["one","two","embedded"]+(["reply"] if offset else []),ids
            assert result[2:]==(True,"douyin_api_comments:risk_empty_body") and replies==order and not opened
        overlap=dict(incomplete,reply_comments=[child,second])
        result,opened,replies=asyncio.run(exercise("hybrid","",[overlap],reply_error="empty_body"))
        assert [c["comment_id"] for c in result[0]]==["one","embedded","also-seen"]
        assert result[2:]==(True,"douyin_api_comments:risk_empty_body") and replies==["one"] and not opened
        conflict=dict(incomplete,reply_comments=[dict(child,reply_id="wrong"),second])
        result,opened,replies=asyncio.run(exercise("api","",[conflict],reply_error="empty_body"))
        assert [c["comment_id"] for c in result[0]]==["one","also-seen"]
        assert result[2:]==(True,"douyin_api_comments:risk_empty_body") and replies==["one"] and not opened
    conflicting_count=dict(complete,reply_comments=[child,second])
    result,opened,replies=asyncio.run(exercise("api","",[conflicting_count],detail=child))
    assert result[2:]==(True,"douyin_api_comments:reply_incomplete") and replies==["one"] and not opened
    missing_total=dict(complete)
    del missing_total["reply_comment_total"]
    result,opened,replies=asyncio.run(exercise("api","",[missing_total]))
    assert result==(verified,"api",True,"douyin_api_comments:reply_incomplete") and not replies and not opened
    # Use the actual native parser on a partial read; the invalid root must
    # not discard an independently verified child or hide the original reason.
    for broken in ({"digg_count":"--"},{"user":"bad"},{"text":{}},{"create_time":10**24}):
        bad=dict(cid="bad",aweme_id="work",**broken)
        result,opened,replies=asyncio.run(exercise("hybrid","",[mixed,bad],detail=child,reply_error="empty_body"))
        assert [c["comment_id"] for c in result[0]]==["one","embedded"],result
        assert result[2:]==(True,"douyin_api_comments:risk_empty_body") and replies==["one"] and not opened
    result,opened,replies=asyncio.run(exercise("api","",[complete,bad],detail=child))
    assert [c["comment_id"] for c in result[0]]==["one","embedded"] and result[2] and not replies
    for mode in ("api","hybrid"):
        result,opened,replies=asyncio.run(exercise(mode,"",[complete],reply_error="empty_body"))
        assert result==(verified,"api",False,"") and not opened and not replies
        # Some native previews contain a placeholder beyond the public count.
        for other in ({},dict(child,cid="blank",text=""),dict(child,cid="bad",root_comment_id="other")):
            preview=dict(complete,reply_comment=[child,other])
            result,opened,replies=asyncio.run(exercise(mode,"",[preview],reply_error="empty_body"))
            assert result==(verified,"api",True,"douyin_api_comments:risk_empty_body"),result
            assert replies==["one"] and not opened
        for other in (dict(child,reply_id="other"),dict(child,text="conflict")):
            preview=dict(complete,reply_comment=[child,other])
            result,opened,replies=asyncio.run(exercise(mode,"",[preview],reply_error="empty_body"))
            assert result[0]==verified[:1] and result[2] and replies==["one"] and not opened
        alternate_parent=dict(child,root_comment_id="one")
        del alternate_parent["reply_id"]
        result,opened,replies=asyncio.run(exercise(mode,"",[dict(complete,reply_comment=[alternate_parent])],reply_error="empty_body"))
        assert result==(verified,"api",False,"") and not opened and not replies
        missing_work=dict(alternate_parent)
        del missing_work["aweme_id"]
        for variant in (missing_work,dict(alternate_parent,reply_id="0"),dict(alternate_parent,aweme_id="other"),
                        dict(alternate_parent,parent_comment_id="different")):
            result,opened,replies=asyncio.run(exercise(mode,"",[dict(complete,reply_comment=[variant])],reply_error="empty_body"))
            assert result[0]==verified[:1] and result[2] and not opened and replies==["one"],result
        nested=dict(child)
        del nested["aweme_id"]
        result,opened,replies=asyncio.run(exercise(mode,"",[dict(complete,reply_comment=[nested])],reply_error="empty_body"))
        assert result==(verified,"api",False,"") and not opened and not replies
        for owner,variant in (({"cid":"one","reply_comment_total":1},nested),
                              (complete,dict(nested,reply_id="other")),
                              (complete,dict(nested,root_comment_id="other"))):
            result,opened,replies=asyncio.run(exercise(mode,"",[dict(owner,reply_comment=[variant])],reply_error="empty_body"))
            assert result[0]==verified[:1] and result[2] and not opened and replies==["one"]
        for key in ("reply_comments","reply_comment_list"):
            alternate=dict(roots[0],**{key:[child]})
            result,opened,replies=asyncio.run(exercise(mode,"",[alternate],reply_error="empty_body"))
            assert result==(verified,"api",False,"") and not opened and not replies
            conflict=dict(complete,**{key:[dict(child,reply_id="other")]})
            result,opened,replies=asyncio.run(exercise(mode,"",[conflict],reply_error="empty_body"))
            assert result[2:] == (True,"douyin_api_comments:risk_empty_body") and replies==["one"] and not opened
        left=dict(complete,reply_comment=[child,{}])
        right=dict(roots[1],reply_comment=[dict(child,reply_id="two")])
        for pair in ([left,right],[right,left]):
            result,opened,replies=asyncio.run(exercise(mode,"",pair,reply_error="empty_body"))
            assert [r["comment_id"] for r in result[0]]==[p["cid"] for p in pair]
            assert result[2] and not opened and replies==[pair[0]["cid"]]
        for count in (1,2):
            preview=dict(complete,reply_comment_total=count,reply_comment_has_more=1)
            result,opened,replies=asyncio.run(exercise(mode,"",[preview],reply_error="empty_body"))
            assert result==(verified,"api",True,"douyin_api_comments:risk_empty_body")
            assert not opened and replies==["one"]
        for wrong in ([dict(child,aweme_id="other")],[dict(child,reply_id="two")],
                      [dict(child,cid="one")],[dict(child,text="")],[dict(child,create_time=0)],
                      [dict(child,user=None)],[child,child],[dict(cid="anon",reply_id="one")]):
            malformed=dict(complete,reply_comment=wrong,reply_comment_total=len(wrong))
            result,opened,replies=asyncio.run(exercise(mode,"",[malformed],reply_error="empty_body"))
            assert result[0]==verified[:1] and result[2] and not opened and replies==["one"]
        for known in ((),("one","two")):
            result,opened,replies=asyncio.run(exercise(mode,"",roots,reply_error="empty_body",known=known))
            fresh=[] if known else [{"comment_id":"one"},{"comment_id":"two"}]
            assert result==(fresh,"api",True,"douyin_api_comments:risk_empty_body"),result
            assert not opened and replies==["one"]
            result,opened,replies=asyncio.run(exercise(mode,"",roots,reply_error="timeout",known=known))
            assert result==(fresh,"api",True,"douyin_api_comments:network:TimeoutError"),result
            assert not opened and replies==["one"]
    assert asyncio.run(exercise("hybrid","",roots[:1]))[0][0]==[{"comment_id":"one"},{"comment_id":"reply"}]
    for reason,rows,status in (("http_429",[],0),("http_403",[],0),("http_406",[],0),
                               ("http_461",[],0),("http_471",[],0),("empty_body",[],0),("logged_out",[],0),("",[],7),
                               ("",[dict(cid="wrong",aweme_id="other")],0)):
        result,opened,replies=asyncio.run(exercise("hybrid",reason,rows,status=status))
        assert result["ok"] is False and not opened and not replies

    # Traverse the installed handler and commit to real ephemeral SQLite
    # twice, including a malformed root and a native empty reply page.
    from sqlmodel import Field, SQLModel, Session, create_engine, select
    from check_ks_work_feed import load_funcs, HttpError
    from types import ModuleType
    from mediahub.xhs_stats_patch import all_edits, DY_REPAIR_EDITS, CHANNELS_REPAIR_EDITS
    from mediahub.douyin_comment_read import fill_missing_comment
    path="app/engine/work_sync.py"
    old=(root/path).read_bytes().replace(b"\r\n",b"\n")
    edits=all_edits(path)
    for before,after in edits[:edits.index(DY_REPAIR_EDITS[path][0])]:
        assert old.count(before.encode())==1
        old=old.replace(before.encode(),after.encode(),1)
    assert transform(path,old)==(work_sync.replace(b"\r\n",b"\n"),"applied")
    for before,after in DY_REPAIR_EDITS[path]:
        assert old.count(before.encode())==1
        old=old.replace(before.encode(),after.encode(),1)
    assert transform(path,old)==(work_sync.replace(b"\r\n",b"\n"),"applied")
    # Also replay upgrades from the last release, with Channels repairs present.
    for before,after in CHANNELS_REPAIR_EDITS[path]:
        assert old.count(before.encode())==1
        old=old.replace(before.encode(),after.encode(),1)
    assert transform(path,old)==(work_sync.replace(b"\r\n",b"\n"),"applied")
    class FixtureAccount(SQLModel,table=True):
        id:int=Field(primary_key=True)
        platform:str="douyin"
        sec_uid:str="owner"
        status:str="active"
        login_revision:int=2
        storage_state:str="local-fixture"
        proxy:str=""
    class FixtureWork(SQLModel,table=True):
        id:int=Field(primary_key=True)
        account_id:int=2
        platform:str="douyin"
        item_id:str="work"
        desc:str=""
        xsec_token:str=""
    class FixtureComment(SQLModel,table=True):
        id:int | None=Field(default=None,primary_key=True)
        platform:str="douyin"
        watch_id:int=0
        aweme_id:str="work"
        comment_id:str
        reply_to:str=""
        text:str=""
        user_sec_uid:str=""
        user_nickname:str=""
        create_time:int=0
    engine=create_engine("sqlite://")
    SQLModel.metadata.create_all(engine,tables=[m.__table__ for m in (FixtureAccount,FixtureWork,FixtureComment)])
    with Session(engine) as s:
        s.add_all([FixtureAccount(id=2),FixtureWork(id=10),
                   FixtureComment(id=19,comment_id="embedded",reply_to="one",user_sec_uid="peer"),
                   FixtureComment(id=20,comment_id="embedded",reply_to="one",user_sec_uid="peer",watch_id=7)])
        s.commit()
    sample=dict(child,user=dict(nickname="fixture",sec_uid="peer"))
    observed=parser_ns["parse_comment"](sample)
    for changes in ({"reply_to":"other"},{"user_sec_uid":"other"},{"watch_id":1},{"create_time":42},{"text":"old"}):
        existing=FixtureComment(**dict(dict(comment_id="embedded",reply_to="one",user_sec_uid="peer"),**changes))
        assert not fill_missing_comment(existing,observed)
    class LocalClient:
        fetch_all_comments=native_ns["fetch_all_comments"]
        def __init__(self,*args,**kwargs):
            self.last_error=""
        @asynccontextmanager
        async def session_scope(self):
            yield
        async def fetch_comments_page(self,*args,**kwargs):
            if transition:
                with Session(engine) as s:
                    if transition=="login":
                        s.get(FixtureAccount,2).login_revision+=1
                    else:
                        s.get(FixtureWork,10).account_id=99
                    s.commit()
            return dict(status_code=0,total=2,has_more=0,comments=[
                dict(cid="malformed",aweme_id="work",digg_count="--",reply_comment_total="--"),
                dict(complete,text="root",reply_comment_total=3,reply_comment=[sample,dict(sample,cid="second")])])
        async def fetch_replies_page(self,*args,**kwargs):
            self.last_error="empty_body"
            return {}
    service=SimpleNamespace(browser=Mock(),_proxy_bad=lambda _:False,_direct_request_ua=lambda _:"ua",
        cfg=SimpleNamespace(engine=SimpleNamespace(request_timeout_seconds=1)))
    storage=ModuleType("app.models")
    storage.AccountWork=FixtureWork
    native=dict(get_session=lambda:Session(engine),select=select,DouyinAccount=FixtureAccount,AccountWork=FixtureWork,
        CommentRecord=FixtureComment,app_runtime=SimpleNamespace(engine=service),HTTPException=HttpError,
        resolve_transport=lambda *a:dict(configured_mode="hybrid",effective_mode="hybrid"),
        dy_cookie_from_state=lambda _:"fixture",DouyinClient=LocalClient,douyin_client_environment=lambda _:{},
        parse_comment=parser_ns["parse_comment"],fetch_comments=AsyncMock(side_effect=AssertionError("unexpected fallback")),
        log=Mock(),XhsApiError=RuntimeError,RednoteApiError=RuntimeError)
    load_funcs(native,works,{"sync_work_comments"})
    load_funcs(native,ast.unparse(method),{"_sync_work_comments_locked"})
    service.sync_work_comments=native["_sync_work_comments_locked"].__get__(service)
    timing=SimpleNamespace(PagePacer=lambda _:SimpleNamespace(step=AsyncMock()),jittered_sleep=AsyncMock())
    with patch.dict(sys.modules,{"app.models":storage,"app.pacing":timing}):
        for transition in ("login","ownership"):
            try:
                asyncio.run(native["sync_work_comments"](10))
            except HttpError as exc:
                assert "douyin_comments_scope" in exc.detail
            else:
                raise AssertionError("account change during read was ignored")
            with Session(engine) as s:
                assert len(s.exec(select(FixtureComment)).all())==2 and not s.get(FixtureComment,19).text
                s.get(FixtureWork,10).account_id=2
                s.commit()
        transition=None
        for index in range(2):
            receipt=asyncio.run(native["sync_work_comments"](10))
            assert receipt["partial"] and receipt["error"]=="douyin_api_comments:risk_empty_body",receipt
            assert receipt["added"]==(2 if not index else 0) and receipt.get("repaired",0)==1-index,receipt
    native["fetch_comments"].assert_not_awaited()
    with Session(engine) as s:
        assert s.get(FixtureComment,19).text=="inline" and s.get(FixtureComment,20).text==""
        assert sorted(v.comment_id for v in s.exec(select(FixtureComment)).all())==["embedded","embedded","one","second"]
        s.add_all([FixtureAccount(id=3,platform="shipinhao"),
                   FixtureWork(id=11,platform="shipinhao",account_id=3),
                   FixtureComment(id=40,platform="shipinhao",comment_id="same",text="原文"),
                   FixtureComment(id=41,platform="shipinhao",comment_id="same",text="原文",watch_id=7)])
        s.commit()
    service.cfg.engine.channels_read_mode="browser"
    service.cfg.engine.comment_max_scrolls=1
    service.cfg.engine.block_media_resources=True
    service.browser.identity_for=lambda acc:SimpleNamespace(account_id=acc.id)
    async def channel_page(browser,identity,item_id,known,**kwargs):
        assert identity.account_id==3 and item_id=="work"
        if transition:
            with Session(engine) as s:
                s.get(FixtureAccount,3).login_revision+=1
                s.commit()
        if "same" in known:
            return [],""
        return [dict(comment_id="same",text="原文",user_nickname="新名字",create_time=1704067201)],""
    native.update(fetch_channels_comments=channel_page,flatten_channels_comments=lambda rows:rows,
                  parse_channels_comment=lambda row:row)
    with patch.dict(sys.modules,{"app.models":storage}):
        transition="login"
        try:
            asyncio.run(native["sync_work_comments"](11))
        except HttpError as exc:
            assert "channels_comments_scope" in exc.detail
        else:
            raise AssertionError("Channels account change during read was ignored")
        transition=None
        for i in range(2):
            receipt=asyncio.run(native["sync_work_comments"](11))
            assert receipt["ok"] and receipt["added"]==0 and receipt.get("repaired",0)==1-i,receipt
    with Session(engine) as s:
        assert s.get(FixtureComment,40).user_nickname=="新名字" and s.get(FixtureComment,40).create_time==1704067201
        assert not s.get(FixtureComment,41).user_nickname and not s.get(FixtureComment,41).create_time
    engine.dispose()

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
