"""Verify XHS statistics repairs against the exact pinned CreatorHub checkout."""
import ast
from pathlib import Path
import tempfile

from mediahub.xhs_stats_patch import PATCHES, transform, repair_xhs_stats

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

    extract=transform("app/platforms/xhs/extract.py",(root/"app/platforms/xhs/extract.py").read_bytes())[0]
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
    assert b'"follower_count": (' in changed and b'"note_count": (' in changed
    profile=(root/"app/services/account_profiles.py").read_bytes()
    changed=transform("app/services/account_profiles.py",profile)[0]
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
    print("CreatorHub XHS follower parsing, daily snapshots and Creator Center traffic enrichment verified")

if __name__=="__main__":
    import sys
    main(sys.argv[1])
