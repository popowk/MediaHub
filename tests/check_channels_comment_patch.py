from pathlib import Path
import sys
from mediahub.channels_comment_patch import PATH,SHA,EDITS,transform,open_scoped_entry,open_scoped_entry_when_ready,open_management_work,MANAGEMENT_ROUTE
from mediahub.source_patch import transform_staged
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

raw=(Path(sys.argv[1])/PATH).read_bytes()
fixed,status=transform(raw)
assert status=="applied",status
compile(fixed,PATH,"exec")
assert transform(fixed)==(None,"already_fixed")
assert transform(raw.replace(b"\n",b"\r\n"))==(fixed.replace(b"\n",b"\r\n"),"applied")
assert transform(raw+b"\n# local change\n")== (None,"skipped_unrecognized_source")
assert b"capture.ingest(resp.url, resp.status, body, payload)" in fixed
assert b"Do not click an unscoped first comment button" in fixed
assert b"for route in (MANAGEMENT_ROUTE, *POST_LIST_URLS):" in fixed
print("Channels native comment response scope, idempotence and syntax verified")

previous,previous_status=transform_staged(raw,SHA,(EDITS,),PATH)
assert previous_status=="applied"
assert transform(previous)==(fixed,"applied")
assert b"capture.record_entry(await open_comment_work_when_ready(" in fixed
assert b"page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator))" in fixed

async def check_entry():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser=await pw.chromium.launch()
        page=await browser.new_page()
        await page.set_content("""<base href="https://channels.weixin.qq.com/">
            <table><tbody><tr data-object-id="B"><td><button id="wrong">评论</button></td></tr>
            <tr><td><a href="/platform/post/list?objectId=A">作品A</a></td>
            <td><button id="right">评论</button></td></tr></tbody></table>""")
        clicked=[]
        async def click(loc,**kwargs):
            clicked.append(await loc.get_attribute("id"))
            await loc.click()
        assert await open_scoped_entry(page,"A",click)=="opened"
        assert clicked==["right"]
        assert await open_scoped_entry(page,"C",click)=="identity_mismatch"
        await page.set_content('<div data-object_id="A"><button id="icon-button" title="查看评论"><span>4</span></button></div>')
        assert await open_scoped_entry(page,"A",click)=="opened"
        assert clicked==["right","icon-button"]
        await page.set_content('<div data-object-id="A"><button>评论</button><button>评论</button></div>')
        assert await open_scoped_entry(page,"A",click)=="ambiguous"
        assert clicked==["right","icon-button"]
        await page.set_content('<div data-object-id="A"><a href="https://channels.weixin.qq.com/?objectId=B">另一个作品</a><button>评论</button></div>')
        assert await open_scoped_entry(page,"A",click)=="identity_mismatch"
        await page.set_content('<div><button>评论</button></div>')
        assert await open_scoped_entry(page,"A",click)=="unscoped"
        await page.set_content('<div><button>返回</button></div>')
        assert await open_scoped_entry(page,"A",click)=="no_control"
        await page.set_content('<div data-object-id="A"><button>评论</button></div>')
        async def failed_click(loc,**kwargs):
            raise RuntimeError("private details")
        assert await open_scoped_entry(page,"A",failed_click)=="click_failed"
        await page.set_content('<button>返回</button>'*801)
        assert await open_scoped_entry(page,"A",click)=="scan_incomplete"
        assert clicked==["right","icon-button"]
        # Inject the next render at the helper's wait boundary, without races.
        await page.set_content('<div data-object-id="A"><button>返回</button></div>')
        waits=[]
        async def render_late_control(seconds):
            waits.append(seconds)
            await page.set_content(
                '<div data-object-id="B"><button id="late-wrong">评论</button></div>'
                '<div data-object-id="A"><button id="late-right">评论</button></div>'
            )
        with patch("mediahub.channels_comment_patch.asyncio", SimpleNamespace(sleep=render_late_control)):
            assert await open_scoped_entry_when_ready(page,"A",click)=="opened"
            assert clicked==["right","icon-button","late-right"]
            assert waits==[0.6]
            await page.set_content('<div><button id="unscoped">评论</button></div>')
            assert await open_scoped_entry_when_ready(page,"A",click)=="unscoped"
            assert waits==[0.6]
            assert clicked==["right","icon-button","late-right"]
        route_page=SimpleNamespace(url=MANAGEMENT_ROUTE,locator=page.locator)
        await page.set_content("""<h1>评论管理</h1><div role="listbox">
            <div id="wrong-work" role="option" data-object-id="B">另一作品 · 1</div>
            <div id="right-work" role="option" data-object-id="A">测试作品 · 1</div>
            </div><aside>全部评论</aside>""")
        assert await open_management_work(route_page,"A",click)=="opened"
        assert clicked[-1]=="right-work"
        await page.set_content("""<h1>评论管理</h1><div role="listbox">
            <div role="option" data-object-id="A">作品一</div>
            <div role="option" data-object-id="A">作品二</div></div>""")
        assert await open_management_work(route_page,"A",click)=="ambiguous"
        await page.set_content("""<h1>评论管理</h1><div role="listbox">
            <div role="option">无可靠标识</div>
            <div role="option" data-object-id="A"><button>删除</button></div></div>""")
        assert await open_management_work(route_page,"A",click)=="no_control"
        route_page.url="https://channels.weixin.qq.com/platform/post/list"
        assert await open_management_work(route_page,"A",click)=="missing"
        assert clicked.count("right-work")==1
        await browser.close()
asyncio.run(check_entry())
