"""Exercise the real creator traffic path on a local, browser-rendered fixture."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, mock

from mediahub.xhs_creator_traffic import read_manager_traffic
from mediahub.xhs_stats_patch import read_xhs_own_works, save_xhs_observations
from mediahub.metrics import Store


class VisibleTableTests(IsolatedAsyncioTestCase):
    async def test_rendered_own_row_without_list_or_private_api(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("Playwright unavailable")
        own="a"*24
        other="b"*24
        manager="https://creator.xiaohongshu.com/new/note-manager"
        def row(ident,plays,reads,title):
            link=f'<a href="https://www.xiaohongshu.com/explore/{ident}" style="display:block;width:25px;height:20px"></a>'
            return (f'<tr><td><div><span>{link}</span></div>{title}</td>'
                    f'<td>{plays}</td><td>{reads}</td></tr>')
        html=('<meta charset="utf-8"><table><thead><tr><th>作品</th><th>播放量</th><th>观看量</th></tr></thead>'
              '<tbody>'+row(own,17,12,"播放量 999")+row(other,101,201,"外部作品")+'</tbody></table>')

        class NoNativeList:
            def __init__(self,page,capture):
                pass
            async def wait(self,*args,**kwargs):
                pass

        async with async_playwright() as driver:
            binary=os.environ.get("MEDIAHUB_TEST_CHROMIUM") or shutil.which("google-chrome") or driver.chromium.executable_path
            if not Path(binary).is_file():
                self.skipTest("Chromium unavailable")
            browser=await driver.chromium.launch(executable_path=binary,args=["--disable-background-networking"])
            try:
                page=await browser.new_page()
                opened=[]
                async def fixture(route):
                    opened.append(route.request.url)
                    if route.request.url==manager:
                        return await route.fulfill(status=200,content_type="text/html; charset=utf-8",body=html)
                    await route.abort()
                await page.route("**/*",fixture)
                seen={};diagnostic={}
                async def fetch(browser,identity,*,traffic=None,own_note_ids=(),**opts):
                    return await read_manager_traffic(page,5,own_note_ids,traffic,mock.AsyncMock(return_value=""),NoNativeList)
                items,error,used=await read_xhs_own_works(mock.AsyncMock(return_value=([{"item_id":own}],"")),
                        fetch,object(),object(),creator_login=False,observations=seen,diagnostics=diagnostic)
                self.assertEqual((error,used,opened),("",True,[manager]))
                self.assertEqual(diagnostic["visible_ids"],1)
                self.assertEqual((items[0]["play_count"],set(seen)),(17,{own}))
                self.assertEqual(seen[own][1],{"reads":12,"plays":17})
                with TemporaryDirectory() as tmp:
                    dbfile=Path(tmp)/"metrics.sqlite"
                    self.assertEqual(save_xhs_observations(5,seen,dbfile)["saved_notes"],1)
                    with Store(dbfile).connect() as db:
                        self.assertEqual(dict(db.execute("SELECT metric,value FROM observation WHERE value IS NOT NULL")),
                                         {"plays":17,"reads":12})
            finally:
                await browser.close()

    async def test_native_v2_icon_pagination_and_catalog_rendering(self):
        import asyncio
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("Playwright unavailable")
        manager="https://creator.xiaohongshu.com/new/note-manager"
        endpoint="https://creator.xiaohongshu.com/api/galaxy/v2/creator/note/user/posted"
        ids=["a"*24,"b"*24]
        class Inbox:
            def __init__(self,page,capture):
                self.queue=asyncio.Queue()
                page.on("response",lambda r:self.queue.put_nowait(r) if capture(r) else None)
            async def wait(self,ms,handler,ready):
                while True:
                    try:
                        response=await asyncio.wait_for(self.queue.get(),min(ms/1000,3))
                    except asyncio.TimeoutError:
                        return
                    await handler(response)
                    if ready():
                        return
        async with async_playwright() as driver:
            binary=os.environ.get("MEDIAHUB_TEST_CHROMIUM") or shutil.which("google-chrome") or driver.chromium.executable_path
            if not Path(binary).is_file():
                self.skipTest("Chromium unavailable")
            browser=await driver.chromium.launch(executable_path=binary,args=["--disable-background-networking"])
            try:
                page=await browser.new_page()
                calls=[]
                async def fixture(route):
                    url=route.request.url
                    if url==manager:
                        return await route.fulfill(content_type="text/html",body="""
                          <div class="el-pagination"><button class="btn-next" onclick="this.disabled=true;load(1)">&gt;</button></div>
                          <script>function load(n){return fetch('/api/galaxy/v2/creator/note/user/posted?tab=0&page='+n)}
                          load(0)</script>""")
                    if url in [endpoint+"?tab=0&page="+str(n) for n in (0,1)]:
                        n=int(url[-1])
                        calls.append(n)
                        return await route.fulfill(json={"code":0,"data":{"notes":[
                            {"note_id":ids[n],"type":"video","video_play_count":42*n,"view_count":98}]}})
                    await route.abort()
                await page.route("**/*",fixture)
                seen,diagnostic={},{}
                async def fetch(browser,identity,*,traffic=None,own_note_ids=(),**opts):
                    return await read_manager_traffic(page,5,own_note_ids,traffic,mock.AsyncMock(return_value=""),Inbox)
                _,error,used=await read_xhs_own_works(mock.AsyncMock(return_value=([{"item_id":i} for i in ids],"")),
                        fetch,object(),object(),creator_login=False,observations=seen,diagnostics=diagnostic)
                self.assertEqual((error,used,calls),("",True,[0,1]))
                self.assertEqual(diagnostic["list_version"],"v2")
                # A second manager has no clickable controls. Its own first page
                # establishes the V2 list and the same listener handles page 1.
                page=await browser.new_page()
                calls.clear()
                async def no_pager(route):
                    if route.request.url==manager:
                        return await route.fulfill(content_type="text/html",body=
                            "<script>fetch('/api/galaxy/v2/creator/note/user/posted?tab=0&page=0')</script>")
                    await fixture(route)
                await page.route("**/*",no_pager)
                traffic={}
                rows,error=await read_manager_traffic(page,5,ids,traffic,mock.AsyncMock(return_value=""),Inbox)
                self.assertEqual((error,len(rows),calls,traffic.get("pages")),("",2,[0,1],2))
                from mediahub.xhs_stats_patch import collect_creator_pages
                await page.set_content("""<div class="d-pagination"><button aria-current="page">1</button>
                    <button onclick="this.textContent='ok'">2</button></div>""")
                collected={ids[0]:{}}
                async def wait(*args,**kwargs):
                    if await page.get_by_text("ok",exact=True).count():
                        collected[ids[1]]={}
                await collect_creator_pages(page,mock.Mock(wait=wait),None,collected,max_pages=2)
                self.assertEqual(set(collected),set(ids))
                await page.set_content(f'<div style="height:120px;overflow:auto"><div data-note-id="{ids[0]}" style="height:650px"></div></div>')
                collected={ids[0]:{}}
                await collect_creator_pages(page,mock.Mock(wait=wait),None,collected,max_pages=2)
                self.assertGreater(await page.locator("div").first.evaluate("el=>el.scrollTop"),0)
                await page.set_content('<div class="note-list" style="height:120px;overflow:auto"><div class="note-card" style="height:650px"></div></div>')
                await collect_creator_pages(page,mock.Mock(wait=wait),None,collected,max_pages=2)
                self.assertGreater(await page.locator("div").first.evaluate("el=>el.scrollTop"),0)
                views=(Path(__file__).resolve().parents[1]/"mediahub"/"workbench-views.js").read_text(encoding="utf-8")
                render=next(line for line in views.splitlines() if line.startswith("function catalogTraffic("))
                for key,expected in zip(ids,(0,42)):
                    counts=seen[key][1]
                    label=await page.evaluate("row=>{const fmt=String;"+render+";return catalogTraffic(row)}",
                                  {"platform":"xhs","media_type":"video","observed_plays":counts["plays"],
                                   "observed_reads":counts["reads"]})
                    self.assertEqual(label,f"{expected} 播放 / 98 观看")
            finally:
                await browser.close()
