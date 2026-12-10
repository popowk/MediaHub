"""Exercise the real local HTTP UI in a browser, without external platform access."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading

from playwright.sync_api import sync_playwright, expect
from mediahub.web import Workbench, create_server
from http.server import ThreadingHTTPServer
from test_unified_gateway import FixtureHandler


def main():
    out = Path("browser-preview")
    out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        source=root/"upstream.sqlite"
        with closing(sqlite3.connect(source)) as db,db:
            db.executescript("""
            CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform TEXT,nickname TEXT,alias TEXT,group_name TEXT,status TEXT,account_role TEXT,follower_count INTEGER,aweme_count INTEGER);
            INSERT INTO douyinaccount VALUES(1,'douyin','演示账号','运营账号 A','产品组','active','hybrid',1000,1);
            INSERT INTO douyinaccount VALUES(2,'xhs','演示账号','运营账号 B','产品组','active','hybrid',800,1);
            CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT,media_type TEXT,create_time INTEGER,fetched_at TEXT,status TEXT,play_count INTEGER,like_count INTEGER,comment_count INTEGER,share_count INTEGER,collect_count INTEGER);
            INSERT INTO accountwork VALUES(1,'douyin',1,'demo-1','产品演示','video',1790000000,'2026-12-09','',175,24,4,3,2);
            INSERT INTO accountwork VALUES(2,'xhs',2,'demo-2','产品演示','video',1790000000,'2026-12-09','',140,19,2,1,1);
            """)
        upstream=ThreadingHTTPServer(("127.0.0.1",0),FixtureHandler)
        upstream.received=[]
        upstream_thread=threading.Thread(target=upstream.serve_forever,daemon=True)
        upstream_thread.start()
        service=Workbench(source,root/"data"/"metrics.sqlite",upstream.server_address[1])
        now=datetime.now(timezone.utc)
        for p,a,item,delta in [("douyin","1","demo-1",75),("xhs","2","demo-2",40)]:
            service.store.observe(p,a,item,now-timedelta(days=8),{"plays":100,"likes":10},"demo")
            service.store.observe(p,a,item,now-timedelta(days=1),{"plays":100+delta,"likes":20},"demo")
        server=create_server(service,0)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        errors=[]
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch()
                page=browser.new_page(viewport={"width":1440,"height":1000},color_scheme="light")
                page.on("pageerror",lambda error: errors.append(str(error)))
                initial_requests=[]
                page.on("request",lambda req: initial_requests.append(req.url))
                page.goto("http://127.0.0.1:"+str(server.server_address[1]))
                expect(page.locator("#cards .kpi")).to_have_count(7)
                expect(page.locator("#platform-chart .chart-row")).to_have_count(2)
                expect(page.locator("#platform-chart .chart-value").first).to_have_text("175")
                expect(page.locator("#cards .number").first).to_have_text("315")
                expect(page.locator("#report-state")).to_have_attribute("data-state","ready")
                expect(page.locator("#accounts tr").first.locator("td").nth(4)).to_have_text("175")
                expect(page.locator("#platform-totals tr").first.locator("td").nth(2)).to_have_text("175 (1/1)")
                expect(page.locator("#rank-rows tr").first.locator("td").nth(4)).to_have_text("175")
                expect(page.locator("#rank-rows")).to_contain_text("运营账号 A")
                expect(page.locator("#accounts").locator("..").locator("[data-period-column]").first).not_to_be_visible()
                page.locator("#platform-chart-basis").select_option("delta")
                expect(page.locator("#platform-chart .chart-value").first).to_have_text("75")
                expect(page.locator("#accounts tr").first.locator("td").nth(4)).to_have_text("75")
                expect(page.locator("#rank-rows tr").first.locator("td").nth(4)).to_have_text("75")
                expect(page.locator("#platform-totals tr").first.locator("td").nth(2)).to_have_text("75 (1/1)")
                page.locator("#compare").select_option("previous")
                expect(page.locator("#export")).to_be_disabled()
                expect(page.locator("#export-xlsx")).to_be_disabled()
                page.locator("#filters button[type=submit]").click()
                expect(page.locator("#comparison-panel")).to_be_visible()
                expect(page.locator("#export")).to_be_enabled()
                expect(page.locator("#accounts").locator("..").locator("[data-period-column]").first).to_be_visible()
                page.locator("#compare").select_option("")
                expect(page.locator("#export")).to_be_disabled()
                page.locator("#filters button[type=submit]").click()
                expect(page.locator("#comparison-panel")).not_to_be_visible()
                expect(page.locator("#export")).to_be_enabled()
                expect(page.locator("#report-group option")).to_have_count(2)
                expect(page.locator("#accounts-platform option")).to_have_count(6)
                expect(page.locator("#login-platform option")).to_have_count(5)
                expect(page.locator("#trend-metric option")).to_have_count(7)
                assert not any("/api/maintenance" in u or "/api/schedules" in u or "/api/notifications" in u for u in initial_requests),initial_requests
                before_filters=page.locator("#filters").bounding_box()
                page.locator("#report-account-summary").click()
                expect(page.locator("#report-account-options")).to_be_visible()
                after_filters=page.locator("#filters").bounding_box()
                assert abs(before_filters["height"]-after_filters["height"])<=1,(before_filters,after_filters)
                page.keyboard.press("Escape")
                expect(page.locator("#report-account-picker")).not_to_have_attribute("open","")
                page.screenshot(path=str(out/"overview-light.png"),full_page=True)
                page.locator("#platform-chart-metric").select_option("likes")
                expect(page.locator("#platform-chart .chart-value").first).to_have_text("10")
                # Query a period containing only the first snapshot. Counts
                # remain visible but the growth is genuinely unknown.
                page.evaluate("""()=>{for(const [id,days] of [["start",9],["end",7]]){const el=document.getElementById(id),d=new Date(Date.now()-days*86400000);d.setMinutes(d.getMinutes()-d.getTimezoneOffset());el.value=d.toISOString().slice(0,16);el.dispatchEvent(new Event("change"));}}""")
                page.locator("#filters button[type=submit]").click()
                expect(page.locator("#report-state")).to_contain_text("区间增量缺少可比较快照")
                expect(page.locator("#cards .number").first).to_have_text("200")
                expect(page.locator("#cards .period-change").first).to_contain_text("—")
                page.locator("#week").click()
                expect(page.locator("#cards .number").first).to_have_text("315")
                page.locator("#tab-ai").click()
                expect(page.locator("#ai-pane")).to_be_visible()
                expect(page.locator("#overview-pane")).not_to_be_visible()
                page.locator("#tab-overview").click()
                expect(page.locator("#overview-pane")).to_be_visible()
                for tab in ("account-list","work-list","notify-view","logs-view","settings-view","report"):
                    page.locator(f'.nav-button[data-tab="{tab}"]').click()
                    expect(page.locator("#view-"+tab)).to_be_visible()
                page.locator('.nav-button[data-tab="settings-view"]').click()
                expect(page.locator("#settings-model")).to_be_visible()
                expect(page.locator("#view-maintenance")).not_to_be_visible()
                page.locator("#settings-tab-maintenance").click()
                expect(page.locator("#view-maintenance")).to_be_visible()
                expect(page.locator("#settings-model")).not_to_be_visible()
                expect(page.locator("#update-stage")).to_have_text("检查并下载")
                expect(page.locator("#version")).not_to_be_empty()
                expect(page.locator("#update-stage")).to_be_enabled()
                expect(page.locator("#update-install")).to_be_disabled()
                expect(page.locator("#backup-cleanup")).to_be_disabled()
                page.locator("#backup-create").click()
                expect(page.locator("#maintenance-message")).to_contain_text("已备份")
                expect(page.locator("#backup-list tr")).to_have_count(1)
                assert page.locator("#maintenance-message").bounding_box()["y"]<page.locator("#backup-list").bounding_box()["y"]
                page.screenshot(path=str(out/"settings-maintenance.png"),full_page=True)
                page.locator("#settings-tab-network").click()
                expect(page.locator("#settings-network")).to_be_visible()
                expect(page.locator("#network-enabled")).to_be_enabled()
                expect(page.locator("#network-enabled")).not_to_be_checked()
                expect(page.locator("#network-username")).to_be_disabled()
                expect(page.locator("#network-port")).to_have_value(str(server.server_address[1]))
                page.locator("#network-enabled").check()
                expect(page.locator("#network-username")).to_be_enabled()
                page.locator("#network-enabled").uncheck()
                page.locator("#network-save").click()
                expect(page.locator("#network-message")).to_contain_text("配置已保存")
                page.screenshot(path=str(out/"settings-network.png"),full_page=True)
                page.locator('.nav-button[data-tab="notify-view"]').click()
                expect(page.locator("#notify-feishu")).to_be_visible()
                page.locator("#notify-tab-alert").click()
                expect(page.locator("#notify-alert")).to_be_visible()
                expect(page.locator("#notify-feishu")).not_to_be_visible()
                page.locator("#alert-config summary").click()
                expect(page.locator("#alert-account option")).to_have_count(3)
                page.screenshot(path=str(out/"notifications.png"),full_page=True)
                page.locator('.nav-button[data-tab="report"]').click()
                page.locator("#report-group").select_option("产品组")
                page.locator("#report-account-summary").click()
                page.locator("#report-account-options input[value='1']").check()
                page.locator("#filters button[type=submit]").click()
                expect(page.locator("#accounts tr")).to_have_count(1)
                expect(page.locator("#accounts")).to_contain_text("运营账号 A")
                expect(page.locator('[data-tab="keyword-list"]')).to_have_count(0)
                expect(page.locator("#view-keyword-list")).to_have_count(0)
                expect(page.locator("#upstream")).to_be_enabled()
                before=page.locator(".workspace-switch").bounding_box()
                page.locator("#upstream").click()
                frame=page.frame_locator("#native-frame")
                expect(frame.locator("body")).to_contain_text("CreatorHub")
                expect(frame.locator("html")).to_have_attribute("data-mediahub-embedded","true")
                expect(frame.locator(".brand-sub")).not_to_be_visible()
                expect(frame.locator('[data-tab="accounts"]')).to_be_visible()
                expect(frame.locator('[data-tab="remix-studio"]')).not_to_be_visible()
                page.locator("#native-nav-mode").click()
                expect(frame.locator('[data-tab="remix-studio"]')).to_be_visible()
                expect(frame.locator('[data-tab="collections"]')).not_to_be_visible()
                expect(frame.locator('[data-tab="notifications"]')).not_to_be_visible()
                expect(frame.locator('[data-section="webhooks"]')).not_to_be_visible()
                page.locator("#native-nav-mode").click()
                expect(frame.locator('[data-tab="remix-studio"]')).not_to_be_visible()
                page.locator("#theme-choice").select_option("dark")
                expect(page.locator("html")).to_have_attribute("data-theme","dark")
                assert page.evaluate("JSON.parse(localStorage.getItem('creatorhub-appearance')).theme")=="dark"
                page.locator("#theme-choice").select_option("system")
                expect(page.locator("html")).to_have_attribute("data-theme","light")
                frame.locator("#draft").fill("keep-state")
                frame.locator("#go").click()
                expect(frame.locator("#result")).to_have_text("/creatorhub/api/settings")
                # Computed root paths must not escape into MediaHub API routes.
                native=page.frames[-1]
                assert native.evaluate("async()=>{const r=await fetch(['','api','settings'].join('/'));return (await r.json()).path;}")=="/creatorhub/api/settings"
                assert native.evaluate("async()=>{const r=await fetch(new Request(location.origin+['','api','settings'].join('/')));return (await r.json()).path;}")=="/creatorhub/api/settings"
                expect(page.locator("header")).to_be_visible()
                expect(page.locator("#upstream")).to_have_text("CreatorHub")
                expect(page.locator("#upstream")).to_have_attribute("aria-pressed","true")
                expect(page.locator("#workspace-mediahub")).to_have_attribute("aria-pressed","false")
                after=page.locator(".workspace-switch").bounding_box()
                assert abs(before["x"]-after["x"])<=1 and abs(before["y"]-after["y"])<=1,(before,after)
                page.screenshot(path=str(out/"creatorhub-switch.png"))
                page.locator("#workspace-mediahub").click()
                expect(page.locator("#mediahub-workspace")).to_be_visible()
                expect(page.locator("#accounts")).to_contain_text("运营账号 A")
                page.locator("#upstream").click()
                expect(frame.locator("#draft")).to_have_value("keep-state")
                page.locator("#workspace-mediahub").click()
                page.emulate_media(color_scheme="dark")
                expect(page.locator("html")).to_have_attribute("data-theme","dark")
                page.screenshot(path=str(out/"overview-dark.png"),full_page=True)
                page.set_viewport_size({"width":390,"height":844})
                page.screenshot(path=str(out/"overview-mobile.png"),full_page=True)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "mobile page overflows"
                assert not errors, errors
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            upstream.shutdown()
            upstream.server_close()
            upstream_thread.join(timeout=5)
            for handler in list(service.logger.handlers):
                service.logger.removeHandler(handler)
                handler.close()


if __name__=="__main__":
    main()
