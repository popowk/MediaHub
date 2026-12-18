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
