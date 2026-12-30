"""Exercise the real local HTTP UI in a browser, without external platform access."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import os
import sqlite3
import json
import re
import tempfile
import threading

from playwright.sync_api import sync_playwright, expect
from mediahub.web import Workbench, create_server
from http.server import ThreadingHTTPServer
from test_unified_gateway import FixtureHandler, running
from test_lan_session import LanUpstream, TestLan, seed_messages
from mediahub.network import verifier


def wait_for_idle(page, predicate):
    # Playwright's wait_for_function re-evaluates a string after the first
    # animation frame. Pass a fixed function once so subsequent frames keep
    # working under the workbench's CSP without enabling unsafe-eval.
    page.evaluate("""async () => {
        const idle = """+predicate+""";
        const deadline = performance.now()+10000;
        while(!idle()){
            if(performance.now()>deadline)throw Error("workbench did not become idle");
            await new Promise(requestAnimationFrame);
        }
    }""")


def lan_smoke(browser, root):
    upstream=ThreadingHTTPServer(("127.0.0.1",0),LanUpstream)
    upstream.received=[]
    with running(upstream):
        wb=Workbench(root/"lan.db",root/"lan"/"metrics.sqlite",upstream.server_address[1])
        seed_messages(wb)
        from mediahub.interaction_probe import douyin_events,save_observation
        import time
        notices=[{"nid":102,"type":400,"aweme_id":"77","create_time":int(time.time())},
                 {"nid":103,"aweme_id":"78","create_time":int(time.time()),
                  "comment":{"comment":{"cid":"31","text":"保留留言原文","deleted":True}}}]
        save_observation(wb.interaction_probe.path,"douyin",1,"notifications",200,"notice_list_v2",2,
                         douyin_events(notices))
        access=TestLan(password_verifier=verifier("test-lan"),session_login=True)
        errors=[]
        try:
            with running(create_server(wb,0,access)) as base:
                page=browser.new_page(viewport={"width":1440,"height":1000})
                page.on("pageerror",lambda error: errors.append(str(error)))
                page.on("response",lambda r: errors.append(r.url) if r.status in (401,403) else None)
                # Loopback is treated as secure by Chromium. Simulate the missing HTTP API.
                page.add_init_script("Object.defineProperty(crypto,'randomUUID',{value:undefined})")
                page.goto(base+"/")
                page.locator("#password").fill("test-lan")
                page.locator("#submit").click()
                expect(page.locator("#lan-logout")).to_be_visible()
                assert re.fullmatch("[0-9a-f]{32}",page.evaluate("newSubmissionKey()"))
                expect(page.locator('.sidebar [data-tab="comments-view"]')).to_have_count(0)
                page.locator('.nav-button[data-tab="interaction-view"]').click()
                rows=page.locator("#interaction-rows")
                expect(rows).to_contain_text("测试互动")
                expect(rows).to_contain_text("客户留言")
                expect(rows).to_contain_text("不同平台")
                preview=rows.locator("tr").filter(has_text="通知汇总")
                expect(preview).to_contain_text("作品 ID 77")
                expect(preview).to_contain_text("1 条")
                expect(preview.locator("button")).to_have_count(0)
                expect(preview).to_contain_text("未获取原文")
                removed=rows.locator("tr").filter(has_text="保留留言原文")
                expect(removed).to_contain_text("已删除")
                expect(removed.locator("button,input")).to_have_count(0)
                expect(rows.locator("tr")).to_have_count(7)
                work=rows.locator("tr").filter(has_text="第二个账号")
                expect(work).to_contain_text("作品评论")
                expect(work.locator("input")).to_have_count(1)
                work.get_by_role("button",name="标记处理",exact=True).click()
                expect(work).to_contain_text("撤销处理")
                native=rows.locator("tr").filter(has_text="测试互动")
                native.get_by_role("button",name="标记处理",exact=True).click()
                expect(native).to_contain_text("撤销处理")
                native.locator("input").check()
                work.locator("input").check()
                page.once("dialog",lambda dialog:dialog.accept())
                page.locator("#interaction-batch-undo").click()
                expect(work).to_contain_text("标记处理")
                expect(native).to_contain_text("标记处理")
                work.get_by_role("button",name="回复",exact=True).click()
                expect(page.locator("#comment-reply-panel")).to_be_visible()
                page.locator("#comment-draft-content").fill("统一草稿")
                page.locator("#comment-draft-save").click()
                expect(work).to_contain_text("继续回复")
                page.locator("#comment-draft-close").click()
                page.locator("#interaction-search").fill("第二个账号")
                expect(rows.locator("tr")).to_have_count(1)
                expect(work).to_contain_text("第二个账号")
                page.locator('.nav-button[data-tab="inbox-view"]').click()
                expect(page.locator("#inbox-conversations")).to_contain_text("测试访客")
                from mediahub.dm_queue import message_identity
                stamp=int(time.time())
                with closing(sqlite3.connect(wb.source)) as db,db:
                    db.execute("INSERT INTO dmmessage VALUES(2,'douyin',1,'fresh','new','in','新客户咨询','text',?)",(stamp,))
                event=message_identity(dict(platform="douyin",account_id=1,conv_id="fresh",msg_id="new"))
                with closing(wb.dm_queue.connect()) as db,db:
                    db.execute("""INSERT INTO dm_delivery(route_id,event_id,target,platform,account,event_time,
                        source_id,queued_at) VALUES('test',?,'','douyin','1',?,2,?)""",(event,stamp,stamp))
                fresh=page.locator("#inbox-conversations button").filter(has_text="新客户咨询")
                expect(fresh).to_contain_text("会话资料同步中",timeout=8000)
                fresh.click()
                expect(page.locator("#inbox-thread")).to_contain_text("新客户咨询")
                expect(page.locator("#inbox-text")).to_be_disabled()
                with closing(sqlite3.connect(wb.source)) as db,db:
                    db.execute("INSERT INTO dmconversation VALUES(2,'douyin',1,'fresh','客户已确认','user2','','新客户咨询',?,1)",(stamp,))
                expect(fresh).to_have_count(1)
                expect(fresh).to_contain_text("客户已确认",timeout=8000)
                expect(page.locator("#inbox-text")).to_be_enabled()
                expect(page.locator("#inbox-sync-now")).to_be_enabled()
                page.locator('.nav-button[data-tab="settings-view"]').click()
                expect(page.locator("#settings-tab-network")).to_be_visible()
                assert not errors,errors
                page.locator("#lan-logout").click()
                expect(page.locator("#login")).to_be_visible()
                page.close()
        finally:
            for handler in list(wb.logger.handlers):
                wb.logger.removeHandler(handler)
                handler.close()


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
        yesterday=(now.astimezone(timezone(timedelta(hours=8))).date()-timedelta(days=1)).isoformat()
        with sqlite3.connect(source) as fixture:
            fixture.execute("CREATE TABLE accountstatsnapshot(platform TEXT,account_id INTEGER,date TEXT,follower_count INTEGER)")
            fixture.executemany("INSERT INTO accountstatsnapshot VALUES (?,?,?,?)",[("douyin",1,yesterday,1000),("xhs",2,yesterday,800)])
        fixture.close()
        for p,a,item,delta in [("douyin","1","demo-1",75),("xhs","2","demo-2",40)]:
            service.store.observe(p,a,item,now-timedelta(days=8),{"plays":100,"likes":10},"demo")
            service.store.observe(p,a,item,now-timedelta(days=1),{"plays":100+delta,"likes":20},"demo")
        server=create_server(service,0)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        errors=[]
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ.get("MEDIAHUB_TEST_CHROMIUM"))
                page=browser.new_page(viewport={"width":1440,"height":1000},color_scheme="light")
                page.on("pageerror",lambda error: errors.append(str(error)))
                initial_requests=[]
                page.on("request",lambda req: initial_requests.append(req.url))
                page.goto("http://127.0.0.1:"+str(server.server_address[1]))
                expect(page.locator("#cards .kpi")).to_have_count(7)
                size=page.locator("#report-works-page-size")
                expect(size).to_have_value("50")
                size.select_option("100")
                expect(size).to_have_value("100")
                expect(page.locator("#page")).to_have_text("1 / 1")
                page.reload()
                expect(page.locator("#cards .kpi")).to_have_count(7)
                expect(size).to_have_value("100")
                size.select_option("50")
                expect(page.locator("#followers-panel")).to_be_visible()
                expect(page.locator("#followers-summary")).to_contain_text("1,800")
                expect(page.locator("#followers-accounts tr")).to_have_count(2)
                expect(page.locator("#followers-accounts tr").last).to_contain_text("运营账号 B")
                expect(page.locator("#followers-trend tr")).to_have_count(1)
                expect(page.locator("#platform-chart .chart-row")).to_have_count(2)
                expect(page.locator("#platform-chart .chart-value").first).to_have_text("175")
                expect(page.locator("#cards .number").first).to_have_text("315")
                expect(page.locator("#report-state")).to_have_attribute("data-state","ready")
                expect(page.locator("#accounts tr").first.locator("td").nth(4)).to_have_text("175")
                expect(page.locator("#platform-totals tr").first.locator("td").nth(2)).to_have_text("175 (1/1)")
                expect(page.locator("#rank-rows tr").first.locator("td").nth(4)).to_have_text("175")
                expect(page.locator("#rank-rows")).to_contain_text("运营账号 A")
                expect(page.locator("#accounts").locator("..").locator("[data-period-column]").first).not_to_be_visible()
                expect(page.locator('#report-periods [data-period="total"]')).to_have_attribute("aria-pressed","true")
                expect(page.locator("#report-start-field")).not_to_be_visible()
                expect(page.locator("#weekly-panel")).to_be_visible()
                expect(page.locator("#weekly-rows tr")).to_have_count(7)
                expect(page.locator("#weekly-rows tr").first.locator("td").nth(1)).to_have_text("315")
                expect(page.locator("#compare")).to_be_disabled()
                # Calendar presets use Beijing time, independent of browser timezone.
                fixed=page.evaluate("""()=>Object.fromEntries(["total","this-week","last-week","this-month","last-month"].map(p=>[p,periodWindow(p,Date.parse("2026-01-01T02:30:00Z"))]))""")
                assert fixed=={
                    "total":["1970-01-01T08:00","2026-01-01T10:30"],
                    "this-week":["2025-12-29T00:00","2026-01-01T10:30"],
                    "last-week":["2025-12-22T00:00","2025-12-29T00:00"],
                    "this-month":["2026-01-01T00:00","2026-01-01T10:30"],
                    "last-month":["2025-12-01T00:00","2026-01-01T00:00"],
                },fixed
                for period,label in (("this-week","本周"),("last-week","上周"),("this-month","本月"),("last-month","上月")):
                    page.locator(f'#report-periods [data-period="{period}"]').click()
                    expect(page.locator("#report-state")).to_have_attribute("data-state","ready")
                    expect(page.locator("#report-state")).to_contain_text(label)
                    expect(page.locator("#cards .kpi-label").first).to_have_text("播放期末累计")
                    expect(page.locator("#platform-chart-basis")).to_have_value("end")
                page.locator('#report-periods [data-period="custom"]').click()
                expect(page.locator("#report-start-field")).to_be_visible()
                page.evaluate("""()=>{for(const [id,days] of [["start",7],["end",0]]){document.getElementById(id).value=new Date(Date.now()-days*86400000+8*3600000).toISOString().slice(0,16);}}""")
                page.locator("#filters button[type=submit]").click()
                expect(page.locator("#report-state")).to_have_attribute("data-state","ready")
                expect(page.locator("#cards .number").first).to_have_text("315")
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
                page.evaluate("""()=>{const box=document.querySelector("#report-account-options"),node=box.querySelector("input"),group=document.querySelector("#report-group"),option=group.options[0];
                    if(!node)throw Error("missing report account");node.checked=true;node.focus();renderReportAccountOptions();
                    if(box.querySelector("input")!==node||!node.checked||document.activeElement!==node)throw Error("unchanged account controls rebuilt");
                    renderReportAccountOptions(true);if(node.checked)throw Error("clear selection failed");
                    const specs=[...group.options].map(o=>[o.text,o.value]);
                    if(syncSelectOptions(group,specs)||group.options[0]!==option)throw Error("unchanged select rebuilt");}""")
                after_filters=page.locator("#filters").bounding_box()
                assert abs(before_filters["height"]-after_filters["height"])<=1,(before_filters,after_filters)
                page.keyboard.press("Escape")
                expect(page.locator("#report-account-picker")).not_to_have_attribute("open","")
                page.evaluate("""()=>{const saved=current,metric=document.querySelector("#platform-chart-metric"),old=metric.value;
                    try{current={...saved,platforms:[{platform:"xhs",metrics:{plays:{end:null,delta:null},reads:{end:12345,delta:100}}}]};
                      metric.value="plays";renderPlatformChart();
                      const row=document.querySelector("#platform-chart .chart-row");
                      if(!row.textContent.includes("阅读")||row.querySelector(".chart-fill").style.width!=="100%")throw Error("missing XHS traffic bar");
                      const data=current.platforms[0].metrics;
                      const basis=document.querySelector("#platform-chart-basis").value;
                      data.reads={end:54,delta:18,total:174,end_covered:7,covered:4};renderPlatformChart();
                      const text=document.querySelector("#platform-chart .chart-coverage").textContent;
                      if(!text.includes(basis==="end"?"覆盖 7/174":"覆盖 4/174"))throw Error(text);
                      const label=document.querySelector("#platform-chart .chart-value").textContent;
                      if(!label.includes(basis==="end"?"小计 54 观看/阅读":"小计 18 观看/阅读")||label.includes("播放"))throw Error(label);
                      current.platforms[0].metrics.plays.end=500;current.platforms[0].metrics.plays.delta=50;renderPlatformChart();
                      if(document.querySelector("#platform-chart .chart-value").textContent.includes("阅读"))throw Error("explicit playback hidden");
                    }finally{current=saved;metric.value=old;renderPlatformChart();}}""")
                page.screenshot(path=str(out/"overview-light.png"),full_page=True)
                page.locator("#platform-chart-metric").select_option("likes")
                expect(page.locator("#platform-chart .chart-value").first).to_have_text("10")
                # Query a period containing only the first snapshot. Counts
                # remain visible but the growth is genuinely unknown.
                page.evaluate("""()=>{for(const [id,days] of [["start",9],["end",7]]){const el=document.getElementById(id),d=new Date(Date.now()-days*86400000);d.setUTCHours(d.getUTCHours()+8);el.value=d.toISOString().slice(0,16);el.dispatchEvent(new Event("change"));}}""")
                page.locator("#filters button[type=submit]").click()
                expect(page.locator("#report-state")).to_contain_text("区间增量缺少可比较快照")
                expect(page.locator("#cards .number").first).to_have_text("200")
                expect(page.locator("#cards .period-change").first).to_contain_text("—")
                page.locator('#report-periods [data-period="total"]').click()
                expect(page.locator("#cards .number").first).to_have_text("315")
                page.locator("#tab-ai").click()
                expect(page.locator("#tab-ai")).to_have_text("报告")
                expect(page.locator("#local-output h2")).to_be_visible(timeout=15000)
                expect(page.locator("#local-output")).to_contain_text("统计周期")
                for style in ("review","brief"):
                    with page.expect_response(lambda r:"/api/local-report?" in r.url and "style="+style in r.url) as switched:
                        page.locator("#local-style").select_option(style)
                    assert "collect=" not in switched.value.url and "save=" not in switched.value.url
                    assert switched.value.ok and "覆盖" not in switched.value.json()["markdown"]
                    expect(page.locator("#local-copy")).to_be_enabled()
                with page.expect_response(lambda r:"/api/local-report?" in r.url and "save=1" in r.url and "style=brief" in r.url) as stored:
                    page.locator("#local-save").click()
                local_id=stored.value.json()["id"]
                expect(page.locator("#history")).to_contain_text("本地自动报告")
                # Saving has cancelled the previous timers. A late cache commit
                # must still refresh the visible draft without collecting or saving.
                with page.expect_response(lambda r:"/api/local-report?" in r.url and "save=" not in r.url and "collect=" not in r.url,timeout=16000) as late:
                    service.creator_report_version="late-commit"
                assert late.value.json()["creator_report_version"]=="late-commit"
                assert late.value.json()["local_feedback_version"]==service.interaction_probe.logged_revision
                printable=page.request.get(page.evaluate("location.origin")+"/api/history/"+local_id+"/print")
                assert printable.ok and printable.body().count(b"<button")==1
                page.locator("#optional-analysis summary").first.click()
                expect(page.locator("#ai-pane")).to_be_visible()
                expect(page.locator("#overview-pane")).not_to_be_visible()
                expect(page.locator("#ai-manual-copy")).to_be_enabled()
                page.locator("#ai-manual-copy").click()
                expect(page.locator("#ai-manual-prompt")).to_be_visible()
                prompt=page.locator("#ai-manual-prompt").input_value()
                ident=re.search(r'"request_id":\s*"([a-f0-9]{32})"',prompt).group(1)
                assert "mediahub.report.v1" in prompt
                assert "运营账号 A" not in prompt
                page.locator("#ai-manual-response").fill("invalid")
                page.locator("#ai-manual-import").click()
                expect(page.locator("#ai-manual-status")).to_contain_text("回传格式无效")
                raw=json.dumps({"schema":"mediahub.report.v1","request_id":ident,"markdown":"## 核心结论\n手动报告测试"},ensure_ascii=False)
                page.locator("#ai-manual-response").fill(raw)
                page.locator("#ai-manual-preview").click()
                expect(page.locator("#ai-manual-preview-box")).to_be_visible()
                expect(page.locator("#ai-manual-preview-text")).to_contain_text("手动报告测试")
                expect(page.locator("#ai-manual-preview-scope")).to_contain_text("尚未保存")
                expect(page.locator("#history")).not_to_contain_text("手动导入 AI")
                page.locator("#ai-manual-import").click()
                expect(page.locator("#ai-output")).to_contain_text("手动报告测试")
                expect(page.locator("#download-ai")).to_be_enabled()
                expect(page.locator("#history")).to_contain_text("手动导入 AI")
                page.locator("#ai-manual-close").click()
                expect(page.locator("#ai-manual-panel")).not_to_be_visible()
                # A broken stream must never automatically bill a second request.
                # Use the actual report endpoint and opt into a fresh JSON request.
                from mediahub.ai import ModelConfig
                fixture_model=ModelConfig("http://127.0.0.1:1/v1","fixture")
                with patch.object(service.settings,"get",return_value=fixture_model), patch(
                        "mediahub.web.generate",side_effect=[ValueError("AI stream incomplete"),"完整的非流式报告"]) as generate:
                    expect(page.locator("#ai")).to_be_enabled(timeout=15000)
                    page.locator("#ai").click()
                    retry=page.get_by_role("button",name="改用非流式重新生成")
                    expect(retry).to_be_visible()
                    assert generate.call_count==1
                    expect(page.locator("#download-ai")).to_be_disabled()
                    retry.click()
                    expect(page.locator("#ai-output")).to_contain_text("完整的非流式报告")
                    assert generate.call_count==2 and generate.call_args.kwargs["stream"] is False
                    expect(retry).not_to_be_visible()
                expect(page.locator("#schedule-account option")).to_have_count(3)
                page.locator("#schedule-platform").select_option("douyin")
                expect(page.locator("#schedule-account option")).to_have_count(2)
                expect(page.locator("#schedule-account option").nth(1)).to_have_text("抖音 · 运营账号 A")
                page.locator("#schedule-platform").select_option("")
                page.locator("#tab-overview").click()
                expect(page.locator("#overview-pane")).to_be_visible()
                page.locator('.nav-button[data-tab="account-list"]').click()
                expect(page.locator("#catalog-accounts tr")).to_have_count(2)
                expect(page.locator("#catalog-accounts tr").first).to_contain_text("运营账号 A")
                account_cell=page.locator("#catalog-accounts tr").first.locator("td").nth(1)
                expect(account_cell).not_to_contain_text("运营账号 A · 1")
                expect(account_cell).to_have_attribute("title","账号 ID：1")
                page.get_by_role("button",name="运营账号 B 上移",exact=True).click()
                expect(page.locator("#catalog-accounts tr").first).to_contain_text("运营账号 B")
                expect(page.locator("#accounts-status")).to_have_text("账号顺序已保存")
                page.locator("#accounts-reload").click()
                expect(page.locator("#accounts-status")).to_have_text("2 / 2 个账号")
                expect(page.locator("#catalog-accounts tr").first).to_contain_text("运营账号 B")
                assert page.evaluate("async()=> (await (await fetch('/api/catalog/accounts')).json()).map(a=>a.id)")==[2,1]
                page.get_by_role("button",name="运营账号 B 下移",exact=True).click()
                expect(page.locator("#catalog-accounts tr").first).to_contain_text("运营账号 A")
                page.locator("#accounts-search").fill("运营账号 A")
                expect(page.locator("#catalog-accounts tr")).to_have_count(1)
                expect(page.locator("#catalog-accounts")).to_contain_text("运营账号 A")
                page.locator("#accounts-state").select_option("invalid")
                expect(page.locator("#catalog-accounts")).to_contain_text("暂无匹配账号")
                page.locator("#accounts-state").select_option("")
                page.locator("#catalog-accounts select[aria-label$='更多操作']").select_option("edit")
                expect(page.locator("#account-meta-form")).to_be_visible()
                expect(page.locator("#meta-alias")).to_have_value("运营账号 A")
                page.locator("#meta-close").click()
                page.locator("#accounts-search").fill("")
                expect(page.locator("#catalog-accounts tr")).to_have_count(2)
                expect(page.locator("#account-sync-runs")).not_to_be_visible()
                expect(page.locator("#account-sync-runs tr")).to_have_count(0)
                page.locator("#account-sync-history summary").click()
                expect(page.locator("#account-sync-runs")).to_be_visible()
                expect(page.locator("#account-sync-runs tr").first).to_be_visible()
                page.evaluate("""()=>{const row=document.querySelector("#account-sync-runs tr");
                  renderAccountSyncRuns(accountSyncData.runs);
                  if(row!==document.querySelector("#account-sync-runs tr"))throw Error("unchanged sync history rendered again");}""")
                page.evaluate("""()=>{updateAccountSyncState();
                    const observer=new MutationObserver(()=>{});
                    const box=document.querySelector("#catalog-accounts");
                    observer.observe(box,{subtree:true,childList:true,attributes:true,characterData:true});
                    updateAccountSyncState();
                    const mutations=observer.takeRecords();observer.disconnect();
                    if(mutations.length)throw Error("unchanged account status mutated DOM");}""")
                # Click the normal workbench action, with only the platform backend replaced.
                with patch("mediahub.account_sync.tasks",return_value={}),patch("mediahub.account_sync.catalog.sync_account") as submit:
                    button=page.locator("#catalog-accounts button[data-sync-account='1']")
                    page.evaluate("""()=>{
                        accountSyncData.cooldowns={1:{until:Date.now()/1000+3600,shared:true}};
                        updateAccountSyncState();
                        const b=document.querySelector('#catalog-accounts button[data-sync-account="1"]');
                        const msg=b.closest("td").querySelector(".sync-inline").textContent;
                        if(!b.disabled||!msg.includes("共享网络出口冷却")||!msg.includes("北京时间"))
                            throw Error("missing cooldown");
                        accountSyncData.cooldowns[1].until=1;
                        updateAccountSyncState();
                    }""")
                    expect(button).to_be_enabled()
                    button.click()
                    expect(button).to_have_text("同步中")
                    wait_for_idle(page,"()=>!accountSubmitPending&&!accountSyncPending")
                    run=service.account_sync.public()["runs"][0]
                    assert run["ui_ack_ms"] is None
                    with page.expect_response(lambda r:r.url.endswith("/api/account-sync/rendered")) as ack:
                        service.account_sync.reconcile({"works_sync:1":{"started_at":"fixture","status":"completed"}},
                                                       datetime.now(timezone.utc).timestamp(),service.logger)
                        page.evaluate("loadAccountSyncRuns()")
                    assert ack.value.json()=={"recorded":True}
                    expect(button.locator("xpath=ancestor::td[1]").locator(".sync-inline")).to_contain_text("完成")
                    assert service.account_sync.public()["runs"][0]["ui_ack_ms"] is not None
                    submit.assert_called_once()
                page.locator('.nav-button[data-tab="work-list"]').click()
                expect(page.locator("#catalog-works tr")).to_have_count(2)
                expect(page.locator("#catalog-works tr").first.locator("td")).to_have_count(10)
                expect(page.locator("#catalog-works tr").first.locator("button")).to_have_count(1)
                # A sort change should reuse fresh account/label filter options.
                filter_reads=sum("/api/catalog/work-label-options" in u for u in initial_requests)
                page.locator("#works-sort").select_option("plays")
                expect(page.locator("#catalog-works tr").first.locator("td").nth(4)).to_have_text("175")
                expect(page.locator("#catalog-works tr").first).to_contain_text("运营账号 A")
                expect(page.locator("#catalog-works")).not_to_have_attribute("aria-busy","true")
                assert sum("/api/catalog/work-label-options" in u for u in initial_requests)==filter_reads
                page.locator("#works-query").click()
                expect(page.locator("#catalog-works")).not_to_have_attribute("aria-busy","true")
                assert sum("/api/catalog/work-label-options" in u for u in initial_requests)==filter_reads+1
                page.locator("#works-advanced-summary").click()
                expect(page.locator("#works-tag")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#works-tag")).not_to_be_visible()
                page.locator("#catalog-works .catalog-title-button").first.click()
                expect(page.locator("#work-detail")).to_be_visible()
                expect(page.locator("#snapshot-rows")).to_contain_text("播放")
                page.locator("#detail-close").click()
                # Simulated inbox: never send to a real platform or customer.
                # Capture subscriptions without relying on a live account or a
                # reconnecting HTTP mock. Feed a native event via onmessage.
                page.evaluate("""()=>{for(const stream of inboxNativeStreams.values())stream.close();inboxNativeStreams.clear();
                  window.EventSource=class {constructor(url){this.url=url;this.events={};this.readyState=1;} addEventListener(name,cb){this.events[name]=cb;} close(){this.readyState=2;} };}""")
                xhs_unread={"count":0}
                page.route("**/api/inbox/accounts",lambda route: route.fulfill(json=[
                    {"id":1,"platform":"douyin","name":"运营账号 A","status":"active","supported":True,"unread":3},
                    {"id":2,"platform":"xhs","name":"运营账号 B","status":"active","supported":True,"unread":xhs_unread["count"]},
                    {"id":3,"platform":"kuaishou","name":"快手账号","status":"active","supported":False,"experimental":True},
                    {"id":4,"platform":"shipinhao","name":"视频号账号","status":"active","supported":False,"experimental":True}]))
                realtime={"enabled":False,"limit":4,"accounts":[]}
                def realtime_route(route):
                    if route.request.method=="POST":
                        realtime["enabled"]=route.request.post_data_json["enabled"]
                        realtime["accounts"]=[{"account_id":1,"state":"subscribed"}] if realtime["enabled"] else []
                    route.fulfill(json=realtime)
                page.route("**/api/inbox-realtime",realtime_route)
                poll_config={"enabled":True,"minutes":15,"channels_enabled":False,"accounts":[]}
                page.route("**/api/inbox-sync",lambda route: route.fulfill(json=poll_config))
                def configure_poll(route):
                    poll_config.update(route.request.post_data_json)
                    route.fulfill(json=poll_config)
                page.route("**/api/inbox-sync/configure",configure_poll)
                conversations=[
                    {"account_id":1,"platform":"douyin","account_name":"运营账号 A","conv_id":"c:1","peer_nickname":"客户 A","last_text":"消息 35","last_time":1700000035,"unread_count":1},
                    {"account_id":2,"platform":"xhs","account_name":"运营账号 B","conv_id":"c:1","peer_nickname":"客户 B","last_text":"其他消息","last_time":1700000034,"unread_count":0}]
                conversations.append({"account_id":3,"platform":"kuaishou","account_name":"快手账号","conv_id":"ks:1","peer_nickname":"快手客户","last_text":"试验摘要","last_time":1700000036,"unread_count":0})
                conversations.append({"account_id":1,"platform":"douyin","account_name":"运营账号 A","conv_id":"archive:1","peer_nickname":"历史会话（联系人未知）","last_text":"历史内容","last_time":1700000001,"unread_count":0,"archived":1})
                conversations.append({"account_id":4,"platform":"shipinhao","account_name":"视频号账号","conv_id":"wx:1","peer_nickname":"视频号客户","last_text":"真实历史","last_time":1700000037,"unread_count":0})
                def aggregate(route):
                    from urllib.parse import urlsplit,parse_qs
                    q=parse_qs(urlsplit(route.request.url).query)
                    scope=q.get("account",["all"])[0]
                    unread=q.get("unread",["0"])[0]=="1"
                    search=q.get("search",[""])[0]
                    archived=q.get("archived",["0"])[0]=="1"
                    leads=q.get("leads",["0"])[0]=="1"
                    route.fulfill(json=[c for c in conversations if bool(c.get("archived"))==archived and ((scope=="all" and c["platform"]!="kuaishou") or str(c["account_id"])==scope) and (not unread or c["unread_count"]>0) and (not leads or c["account_id"]==1 and not archived) and (not search or search in c["peer_nickname"] or search=="13800138000" and c["account_id"]==1 and not archived)])
                page.route("**/api/inbox/aggregate?*",aggregate)
                reads=[]
                def mark_read(route):
                    data=route.request.post_data_json
                    reads.append(data)
                    for c in conversations:
                        if c["account_id"]==data["account_id"] and c["conv_id"]==data["conv_id"]:
                            c["unread_count"]=0
                    route.fulfill(json={"ok":True,"scope":"local"})
                page.route("**/api/inbox/mark-read",mark_read)
                page.route("**/api/inbox/sync",lambda route: route.fulfill(json={"state":"collected","fetched":1}))
                page.route("**/api/inbox/history",lambda route: route.fulfill(json={"skipped":False,"fetched":30}))
                def inbox_messages(route):
                    from urllib.parse import urlsplit,parse_qs
                    q=parse_qs(urlsplit(route.request.url).query)
                    limit=int(q["limit"][0])
                    if q.get("conv")==["archive:1"]:
                        route.fulfill(json={"messages":[{"id":99,"text":"历史内容","direction":"in","create_time":1700000001,"msg_type":"text"}],"has_more":False,"limit":limit,"archived":True,"real_count":1,"summary_count":0})
                        return
                    if q.get("account")==["4"]:
                        route.fulfill(json={"messages":[{"id":i,"text":f"视频号消息 {i}","direction":"unknown" if i==1 else "in","create_time":1700000000+i,"msg_type":"text"} for i in range(max(1,13-limit),13)],"has_more":limit<12,"limit":limit,"read_only":False,"can_reply":True,"real_count":min(12,limit),"summary_count":0})
                        return
                    if q.get("account")==["3"]:
                        route.fulfill(json={"messages":[],"has_more":False,"limit":limit,"experimental":True,"preview":{"last_text":"试验摘要","last_time":1700000036}})
                        return
                    route.fulfill(json={"messages":[{"id":i,"text":f"消息 {i}","direction":"in" if i%2 else "out","create_time":1700000000+i,"msg_type":"text"} for i in range(max(1,36-limit),36)],"has_more":limit<35,"limit":limit,"can_reply":True,"contact_phones":[{"number":"13800138000","region":"北京"}] if q.get("account")==["1"] else []})
                page.route("**/api/inbox/messages?*",inbox_messages)
                replies=[]
                receipts=[]
                page.route("**/api/inbox/reply-status?*",lambda route: route.fulfill(json=receipts))
                def inbox_reply(route):
                    replies.append(route.request.post_data_json)
                    if replies[-1]["account_id"]==4:
                        # The receipt is confirmed before the read-side cache catches up.
                        route.fulfill(json={"id":16,"status":"done","sent":True})
                        return
                    receipts.append({"id":15,"status":"pending"})
                    route.fulfill(json={"id":15,"status":"pending","sent":False})
                page.route("**/api/inbox/reply",inbox_reply)
                page.locator('.nav-button[data-tab="inbox-view"]').click()
                expect(page.locator("#inbox-sync-now")).to_be_enabled()
                expect(page.locator("#inbox-account option[value='3']")).to_have_count(0)
                expect(page.locator("#inbox-account option[value='4']")).to_be_enabled()
                expect(page.locator("#inbox-account option[value='4']")).to_contain_text("试验性收发")
                expect(page.locator("#inbox-unread-total")).to_have_text("支持账号本地未读：3 条")
                expect(page.locator("#inbox-nav-unread")).to_be_visible()
                expect(page.locator("#inbox-nav-unread")).to_have_text("3")
                page.evaluate("""()=>{inboxUnreadSummary(inboxAccounts);inboxActions();updateReportActions();
                    const observer=new MutationObserver(()=>{});
                    for(const id of ["inbox-nav-unread","inbox-unread-total","inbox-desktop","inbox-send","inbox-text","export","ai"])
                      observer.observe(document.getElementById(id),{subtree:true,childList:true,attributes:true,characterData:true});
                    inboxUnreadSummary(inboxAccounts);inboxActions();updateReportActions();
                    const mutations=observer.takeRecords();observer.disconnect();
                    if(mutations.length)throw Error("unchanged status caused DOM mutations");}""")
                expect(page.locator("#location-title")).to_have_text("私信管理")
                expect(page.locator("#inbox-account option[value='1']")).to_contain_text("3 未读")
                expect(page.locator(".inbox-conversation").filter(has_text="客户 A").locator(".inbox-conversation-badge")).to_have_text("1")
                assert page.evaluate("""()=>inboxNativeStreams.get(2)?.url.endsWith("account_id=2")""")
                page.evaluate("""()=>{
                    const old=inboxNativeStreams.get(2);
                    upstreamReady=false;inboxUpstreamChanged();inboxNativeSubscriptions(inboxAccounts);
                    if(inboxNativeStreams.size||old.readyState!==2)throw Error("stream opened before readiness");
                    const saved=inboxAccounts;inboxAccounts=[];
                    inboxNativeRetryAt.set(2,Date.now()+60000);
                    upstreamReady=true;inboxUpstreamChanged();
                    if(!inboxNativeRetryAt.has(2))throw Error("empty cache cleared stream cooldown");
                    inboxAccounts=saved;inboxNativeRetryAt.delete(2);inboxUpstreamChanged();
                    const restored=inboxNativeStreams.get(2);
                    inboxNativeSubscriptions(inboxAccounts);
                    if(!restored||restored===old||restored!==inboxNativeStreams.get(2)||!inboxNativeUnreadDirty)
                      throw Error("startup did not restore the local inbox and its single stream");
                }""")
                conversations[1]["unread_count"]=2
                xhs_unread["count"]=2
                page.evaluate("()=>{inboxBusy=true;}")
                page.evaluate("""()=>inboxNativeStreams.get(2).onmessage({data:JSON.stringify({type:"unread",account_id:2,conv_id:"c:1",unread_count:2})})""")
                expect(page.locator("#inbox-nav-unread")).to_have_text("5",timeout=2500)
                page.evaluate("()=>{inboxBusy=false;}")
                expect(page.locator(".inbox-conversation").filter(has_text="客户 B").locator(".inbox-conversation-badge")).to_have_text("2",timeout=2500)
                conversations[1]["unread_count"]=0
                xhs_unread["count"]=0
                page.evaluate("""()=>inboxNativeStreams.get(2).onmessage({data:JSON.stringify({type:"unread",account_id:2,conv_id:"c:1",unread_count:0})})""")
                expect(page.locator(".inbox-conversation").filter(has_text="客户 B").locator(".inbox-conversation-badge")).to_have_count(0,timeout=2500)
                # A superseded stream must not stay in the active map or reconnect
                # immediately. After the cooldown, it is eligible again.
                page.evaluate("""()=>{const stream=inboxNativeStreams.get(2);stream.events.superseded();
                  if(stream.readyState!==2||inboxNativeStreams.has(2))throw Error("stale stream retained");
                  inboxNativeSubscriptions(inboxAccounts);
                  if(inboxNativeStreams.has(2))throw Error("immediate reconnect");
                  inboxNativeRetryAt.set(2,Date.now()-1);
                  inboxNativeSubscriptions(inboxAccounts);
                  if(!inboxNativeStreams.has(2)||inboxNativeStreams.get(2)===stream)throw Error("recovery failed");
                  stream.events.superseded();
                  if(!inboxNativeStreams.has(2))throw Error("old stream retired replacement");}""")
                expect(page.locator("#inbox-receive-settings")).not_to_have_attribute("open","")
                expect(page.locator("#inbox-receive-summary")).to_contain_text("自动收取")
                page.locator("#inbox-receive-settings summary").click()
                expect(page.locator("#inbox-receive-settings")).to_have_attribute("open","")
                expect(page.locator("#inbox-receive-settings .inbox-setting-row")).to_have_count(5)
                expect(page.locator("#inbox-receive-settings")).to_contain_text("视频号掉线提醒")
                for control,status in (("inbox-auto","inbox-poll-status"),("inbox-realtime","inbox-realtime-status"),("inbox-xhs-realtime","inbox-xhs-realtime-status")):
                    assert page.locator("#"+control).evaluate("(node,id)=>node.closest('.inbox-setting-row').contains(document.getElementById(id))",status)
                # An XHS read for the old selection must not overwrite the
                # new account or suppress its queued refresh.
                page.evaluate("""async()=>{await inboxXhsRealtimeStatus();
                    const original=request, select=document.querySelector("#inbox-account"), old=select.value;
                    let rejectOld, calls=[];
                    try{
                      request=(url,options)=>{if(!url.startsWith("/api/inbox-xhs-realtime"))return original(url,options);
                        calls.push(url);
                        if(calls.length===1)return new Promise((_,reject)=>{rejectOld=reject;});
                        return Promise.resolve({enabled:true,auto_reply_enabled:false});};
                      select.value="2";
                      const first=inboxXhsRealtimeStatus();
                      select.value="1";
                      const second=inboxXhsRealtimeStatus();
                      rejectOld(Error("old account error"));
                      await Promise.all([first,second]);
                      if(calls.length!==2||!calls[0].endsWith("account=2")||calls[1]!=="/api/inbox-xhs-realtime")throw Error("new account status refresh dropped");
                      const label=document.querySelector("#inbox-xhs-realtime-status");
                      if(label.textContent.includes("old account error")||!label.textContent.includes("已启用"))throw Error("old account overwrote status");
                      // Non-XHS accounts share a global query; its response
                      // remains valid even if the selected account changes.
                      let resolveGlobal;calls=[];
                      request=(url,options)=>{if(!url.startsWith("/api/inbox-xhs-realtime"))return original(url,options);
                        calls.push(url);return new Promise(resolve=>{resolveGlobal=resolve;});};
                      select.value="1";const globalRead=inboxXhsRealtimeStatus();
                      select.value="3";const sameRead=inboxXhsRealtimeStatus();
                      resolveGlobal({enabled:false,auto_reply_enabled:false});
                      await Promise.all([globalRead,sameRead]);
                      if(calls.length!==1||label.textContent!=="实时接收已关闭")throw Error("shared status response discarded");
                    }finally{request=original;select.value=old;await inboxXhsRealtimeStatus();}
                }""")
                page.evaluate("""()=>{const select=document.querySelector("#inbox-account"),field=document.querySelector("#inbox-text");
                    const old=[select.value,inboxConv,inboxSelectedAccount,field.value];
                    try{select.value="1";inboxConv="test-empty-draft";inboxSelectedAccount=1;
                      field.value="pending draft";inboxRememberDraft();
                      if(inboxDrafts.get(inboxContext())!=="pending draft")throw Error("draft not retained");
                      field.value="  ";inboxRememberDraft();
                      if(inboxDrafts.has(inboxContext()))throw Error("empty draft retained");
                    }finally{[select.value,inboxConv,inboxSelectedAccount,field.value]=old;}}""")
                # Force a background GET to overlap a write. Neither a stale
                # success nor a stale failure may override the user's intent
                # or prevent an authoritative post-write status read.
                page.evaluate("""async()=>{
                    const original=request;
                    const cases=[
                      {state:inboxPollRead,read:inboxPollStatus,write:inboxPollConfigure,
                       url:"/api/inbox-sync",post:"/api/inbox-sync/configure",control:"inbox-auto",label:"inbox-poll-status",
                       old:{enabled:false,minutes:15,channels_enabled:false},fresh:{enabled:true,minutes:15,channels_enabled:false}},
                      {state:inboxDouyinRead,read:inboxDouyinRealtimeStatus,write:()=>$("inbox-realtime").onchange(),
                       url:"/api/inbox-realtime",post:"/api/inbox-realtime",control:"inbox-realtime",label:"inbox-realtime-status",
                       old:{enabled:false,limit:2},fresh:{enabled:true,limit:2}}
                    ];
                    try{
                      for(const c of cases){
                        await c.read();
                        for(const staleFailure of [false,true]){
                          let resolveOld,rejectOld,resolveWrite,reads=0,writes=0;
                          const field=$(c.control);
                          request=(url,options)=>{
                            if(url===c.post&&options?.method==="POST"){
                              writes++;if(JSON.parse(options.body).enabled!==true)throw Error("incorrect write payload");
                              return new Promise(resolve=>{resolveWrite=resolve;});
                            }
                            if(url!==c.url||options?.method==="POST")return original(url,options);
                            reads++;
                            if(reads===1)return new Promise((resolve,reject)=>{resolveOld=resolve;rejectOld=reject;});
                            return Promise.resolve(c.fresh);
                          };
                          const first=c.read(),overlap=c.read();
                          field.checked=true;
                          const save=c.write();
                          if(!field.disabled||writes!==1)throw Error("write not locked: "+c.control);
                          if(staleFailure){
                            rejectOld(Error("stale error"));await first;
                            if(!field.disabled||!field.checked||$(c.label).textContent.includes("stale error"))throw Error("stale error applied: "+c.control);
                            resolveWrite({});
                          }else{
                            resolveWrite({});await Promise.resolve();await Promise.resolve();
                            if(!field.disabled||reads!==1)throw Error("post-write read did not await stale read");
                            resolveOld(c.old);
                          }
                          await Promise.all([first,overlap,save]);
                          if(reads!==2||field.disabled||!field.checked||$(c.label).textContent.includes("stale error"))throw Error("fresh status dropped: "+c.control);
                        }
                        request=original;await c.read();
                      }
                    }finally{request=original;await Promise.all(cases.map(c=>c.read()));}
                }""")
                expect(page.locator("#inbox-realtime")).not_to_be_checked()
                expect(page.locator("#inbox-realtime")).to_be_enabled()
                page.locator("#inbox-account").select_option("1")
                page.locator("#inbox-realtime").check()
                expect(page.locator("#inbox-realtime-status")).to_contain_text("已订阅，等待平台消息")
                page.locator("#inbox-realtime").uncheck()
                expect(page.locator("#inbox-realtime-status")).to_have_text("实时接收已关闭")
                expect(page.locator("#inbox-auto")).to_be_checked()
                expect(page.locator("#inbox-channels-auto")).not_to_be_checked()
                page.once("dialog",lambda dialog:dialog.accept())
                page.locator("#inbox-channels-auto").check()
                expect(page.locator("#inbox-channels-auto")).to_be_enabled()
                assert poll_config["channels_enabled"] is True
                expect(page.locator("#inbox-receive-summary")).to_contain_text("视频号自动")
                page.locator("#inbox-channels-auto").uncheck()
                expect(page.locator("#inbox-channels-auto")).to_be_enabled()
                assert poll_config["channels_enabled"] is False
                expect(page.locator("#inbox-receive-summary")).not_to_contain_text("视频号自动")
                expect(page.locator("#inbox-interval")).to_have_value("15")
                page.locator("#inbox-interval").select_option("5")
                expect(page.locator("#inbox-interval")).to_have_value("5")
                page.locator("#inbox-interval").select_option("30")
                expect(page.locator("#inbox-interval")).to_be_enabled()
                assert poll_config["minutes"]==30
                page.locator("#inbox-auto").uncheck()
                expect(page.locator("#inbox-interval")).to_be_disabled()
                expect(page.locator("#inbox-channels-auto")).to_be_disabled()
                expect(page.locator("#inbox-poll-status")).to_contain_text("已关闭")
                page.locator("#inbox-auto").check()
                expect(page.locator("#inbox-interval")).to_be_enabled()
                page.locator("#inbox-receive-settings summary").click()
                expect(page.locator("#inbox-receive-settings")).not_to_have_attribute("open","")
                page.locator("#inbox-account").select_option("all")
                expect(page.locator("#inbox-conversations button")).to_have_count(3)
                page.locator("#inbox-leads-only").check()
                expect(page.locator("#inbox-conversations button")).to_have_count(1)
                page.locator("#inbox-leads-only").uncheck()
                expect(page.locator("#inbox-conversations button")).to_have_count(3)
                page.evaluate("""async()=>{const original=request,reads=[];await inboxList();
                    const rows=inboxConvs.slice(),box=document.querySelector("#inbox-conversations");
                    box.querySelector("button").focus();
                    request=async(url,options)=>{if(!url.startsWith("/api/inbox/aggregate?"))return original(url,options);
                        return new Promise((resolve,reject)=>{reads.push({resolve,signal:options.signal});options.signal.addEventListener("abort",()=>reject(new DOMException("Aborted","AbortError")),{once:true});});};
                    try{const first=inboxList(),second=inboxList();
                        if(reads.length!==2||!reads[0].signal.aborted||box.getAttribute("aria-busy")!=="true")throw Error("obsolete conversation read not cancelled");
                        const changed=rows.map((r,i)=>i===0?{...r,last_text:"refreshed fixture"}:r);
                        reads[1].resolve(changed);await Promise.all([first,second]);
                        if(box.getAttribute("aria-busy")!=="false"||document.activeElement!==box.querySelector("button"))throw Error("conversation refresh lost keyboard focus");
                    }finally{request=original;await inboxList();}}""")
                page.evaluate("""async()=>{const original=request;let resolve,reads=0;
                    request=async(url,options)=>{if(url!=="/api/inbox/accounts")return original(url,options);
                        reads++;return new Promise(r=>{resolve=r;});};
                    try{if(inboxDirectoryRead)await inboxDirectoryRead;const first=readInboxAccounts(),second=readInboxAccounts();
                        if(reads!==1||first!==second)throw Error("account directory not shared");
                        resolve(inboxAccounts);await Promise.all([first,second]);
                        if(inboxDirectoryRead!==null)throw Error("directory promise not released");
                    }finally{request=original;}}""")
                page.locator("#inbox-search").fill("13800138000")
                expect(page.locator("#inbox-conversations button").filter(has_text="客户 A")).to_have_count(1)
                expect(page.locator("#inbox-conversations button")).to_have_count(1)
                page.locator("#inbox-search").fill("")
                expect(page.locator("#inbox-conversations button")).to_have_count(3)
                page.locator("#inbox-unread-only").check()
                expect(page.locator("#inbox-conversations button")).to_have_count(1)
                page.locator("#inbox-unread-only").uncheck()
                page.locator("#inbox-search").fill("客户 B")
                expect(page.locator("#inbox-conversations button").filter(has_text="客户 A")).to_have_count(0)
                expect(page.locator("#inbox-conversations button").filter(has_text="客户 B")).to_have_count(1)
                page.locator("#inbox-conversations button").filter(has_text="客户 B").click()
                expect(page.locator("#inbox-peer")).to_contain_text("运营账号 B")
                expect(page.locator("#inbox-thread-status")).to_contain_text("最近 30 条")
                page.locator("#inbox-search").fill("")
                expect(page.locator("#inbox-conversations button")).to_have_count(3)
                page.locator("#inbox-conversations button").filter(has_text="客户 A").click()
                expect(page.locator("#inbox-peer")).to_contain_text("运营账号 A")
                expect(page.locator("#inbox-contact-phones")).to_contain_text("13800138000（北京）")
                expect(page.locator("#inbox-contact-phones button")).to_have_text("复制")
                expect(page.locator("#inbox-thread .inbox-message")).to_have_count(30)
                assert page.evaluate("""()=>inboxBubbleText({text:"",msg_type:"1"}).includes("未获取") &&
                    inboxBubbleText({text:"[1]",msg_type:"text"})==="[1]" """)
                expect(page.locator("#inbox-thread .inbox-message:not(.out) button").filter(has_text="去平台撤回")).to_have_count(0)
                # Identical local snapshots should not rebuild the conversation
                # list or chat bubble DOM (and should retain scroll position).
                page.evaluate("""async()=>{await inboxCachedRefresh();
                  const list=document.querySelector("#inbox-conversations button");
                  const message=document.querySelector("#inbox-thread .inbox-message");
                  await inboxCachedRefresh();
                  if(list!==document.querySelector("#inbox-conversations button") ||
                     message!==document.querySelector("#inbox-thread .inbox-message"))
                     throw Error("unchanged inbox snapshot re-rendered");}""")
                # An XHS push for another account must not re-read the
                # open Douyin thread or its outgoing reply status.
                wait_for_idle(page,"()=>!inboxReading&&!inboxBusy&&!inboxUnreadPending")
                page.evaluate("""async()=>{const original=inboxCachedRefresh,calls=[];
                  inboxCachedRefresh=async opts=>{calls.push(opts);};
                  try{
                    clearTimeout(inboxNativeEventTimer);inboxNativeEventTimer=null;
                    inboxNativeDirty=false;inboxNativeUnreadDirty=false;inboxNativeThreadDirty=false;
                    inboxNativeEvent(2,{type:"message",account_id:2,conv_id:"c:1"});
                    clearTimeout(inboxNativeEventTimer);await inboxFlushNativeEvents();
                    if(calls.length!==1||calls[0].thread!==false||calls[0].reply!==false)
                      throw Error("unrelated event refreshed open conversation");
                    inboxNativeEvent(inboxAccount(),{type:"message",account_id:inboxAccount(),conv_id:inboxConv});
                    clearTimeout(inboxNativeEventTimer);await inboxFlushNativeEvents();
                    if(calls.length!==2||calls[1].thread!==true||calls[1].reply!==false)
                      throw Error("matching event failed to refresh open conversation");
                  }finally{inboxCachedRefresh=original;}}""")
                expect(page.locator("#inbox-thread-status")).to_contain_text("最近 30 条")
                page.locator("#inbox-limit").select_option("10")
                expect(page.locator("#inbox-thread .inbox-message")).to_have_count(10)
                expect(page.locator("#inbox-thread .inbox-message").first).to_contain_text("消息 26")
                expect(page.locator("#inbox-thread .inbox-message").last).to_contain_text("消息 35")
                # Hold history and a manual reply open independently. The editor
                # and other conversations must stay usable, including identical
                # conversation IDs under a different account.
                field=page.locator("#inbox-text")
                page.evaluate("""()=>{
                  window.originalPost=postJSON;
                  window.testReplies=[];
                  postJSON=(url,payload)=>{
                    if(url==="/api/inbox/history")return new Promise(resolve=>window.resolveHistory=resolve);
                    if(url==="/api/inbox/reply"){
                      testReplies.push(payload);
                      return new Promise(resolve=>window.resolveReply=resolve);
                    }
                    return originalPost(url,payload);
                  };
                  void inboxHistory();
                }""")
                expect(field).to_be_enabled()
                field.fill("输入法")
                field.dispatch_event("compositionstart")
                field.press("Enter")
                field.dispatch_event("compositionend")
                field.fill("第一行")
                field.press("Shift+Enter")
                field.press("End")
                field.press("a")
                expect(field).to_have_value("第一行\na")
                assert page.evaluate("()=>testReplies.length")==0
                field.press("Enter")
                expect(field).to_have_value("")
                expect(field).to_be_enabled()
                field.fill("下一条草稿")
                field.press("Enter")
                assert page.evaluate("()=>testReplies.map(r=>[r.account_id,r.text])")==[[1,"第一行\na"]]
                page.locator("#inbox-conversations button").filter(has_text="客户 B").click()
                expect(page.locator("#inbox-peer")).to_contain_text("运营账号 B")
                expect(field).to_be_enabled()
                field.fill("另一账号的草稿")
                page.evaluate("""async()=>{
                  resolveHistory({fetched:30});resolveReply({id:14,status:"done",sent:true});
                  postJSON=originalPost;await Promise.resolve();
                }""")
                expect(field).to_have_value("另一账号的草稿")
                page.locator("#inbox-conversations button").filter(has_text="客户 A").click()
                expect(field).to_be_enabled()
                expect(field).to_have_value("下一条草稿")
                field.fill("测试回复")
                field.press("Enter")
                expect(page.locator("#inbox-thread-status")).to_contain_text("已提交发送任务")
                expect(page.locator("#inbox-reply-status")).to_have_text("最近回复：等待发送")
                receipts[0]["status"]="done"
                expect(page.locator("#inbox-reply-status")).to_have_text("最近回复：发送成功",timeout=22000)
                expect(page.locator("#inbox-text")).to_have_value("")
                assert len(replies)==1 and replies[0]["conv_id"]=="c:1" and replies[0]["account_id"]==1
                assert len(replies[0]["key"])==32
                page.locator("#inbox-mark-read").click()
                expect(page.locator("#inbox-thread-status")).to_have_text("已标记本地已读")
                assert reads==[{"account_id":1,"conv_id":"c:1"}]
                page.locator("#inbox-archive-only").check()
                page.locator("#inbox-conversations button").filter(has_text="历史会话").click()
                expect(page.locator("#inbox-thread")).to_contain_text("历史内容")
                expect(page.locator("#inbox-contact-phones")).to_be_hidden()
                expect(page.locator("#inbox-thread-status")).to_contain_text("仅供查看")
                expect(page.locator("#inbox-send")).to_be_disabled()
                expect(page.locator("#inbox-history")).to_be_disabled()
                expect(page.locator("#inbox-mark-read")).to_be_disabled()
                page.locator("#inbox-archive-only").uncheck()
                expect(page.locator("#inbox-account option[value='3']")).to_have_count(0)
                page.locator("#inbox-account").select_option("4")
                page.locator("#inbox-limit").select_option("30")
                page.locator("#inbox-conversations button").filter(has_text="视频号客户").click()
                expect(page.locator("#inbox-thread .inbox-message")).to_have_count(12)
                expect(page.locator("#inbox-thread-status")).to_contain_text("12 条真实消息")
                expect(page.locator("#inbox-thread")).to_contain_text("方向未确认")
                expect(page.locator("#inbox-send")).to_be_disabled()
                expect(page.locator("#inbox-text")).to_be_enabled()
                page.locator("#inbox-text").fill("视频号测试回复")
                expect(page.locator("#inbox-send")).to_be_enabled()
                page.locator("#inbox-send").click()
                expect(page.locator("#inbox-thread-status")).to_contain_text("发送成功")
                expect(page.locator("#inbox-reply-status")).to_have_text("最近回复：发送成功")
                expect(page.locator("#inbox-text")).to_have_value("")
                assert len(replies)==2 and replies[-1]["account_id"]==4 and replies[-1]["conv_id"]=="wx:1",replies
                expect(page.locator("#inbox-history")).to_be_disabled()
                expect(page.locator("#inbox-limit")).to_be_enabled()
                # Exercise the actual failure-confirmation UI without platform traffic.
                sync_calls=[]
                dialogs=[]
                def retry_sync(route):
                    data=route.request.post_data_json
                    sync_calls.append(data)
                    if data.get("force_retry_at")==1700000000:
                        route.fulfill(json={"state":"collected","fetched":1,"messages":12})
                    else:
                        route.fulfill(json={"state":"deferred","cooldown_scope":"local",
                            "previous_state":"upstream_error","stage":"get-finder-username",
                            "remote_http":201,"next_due":1700003600,"force_retry_at":1700000000})
                page.unroute("**/api/inbox/sync")
                page.route("**/api/inbox/sync",retry_sync)
                accept_retry=False
                def retry_dialog(dialog):
                    dialogs.append(dialog.message)
                    if "立即重试" in dialog.message and not accept_retry:
                        dialog.dismiss()
                    else:
                        dialog.accept()
                page.on("dialog",retry_dialog)
                page.locator("#inbox-sync-now").click()
                expect(page.locator("#inbox-status")).to_contain_text("本地采集间隔")
                assert len(sync_calls)==1 and "force_retry_at" not in sync_calls[0],sync_calls
                accept_retry=True
                page.locator("#inbox-sync-now").click()
                expect(page.locator("#inbox-status")).to_contain_text("12 条消息")
                assert len(sync_calls)==3 and sync_calls[-1]["force_retry_at"]==1700000000,sync_calls
                assert sum("立即重试" in message for message in dialogs)==2,dialogs
                page.remove_listener("dialog",retry_dialog)
                page.screenshot(path=str(out/"inbox.png"),full_page=True)
                page.locator('.nav-button[data-tab="report"]').click()
                expect(page.locator("#inbox-nav-unread")).to_have_text("3")
                for tab in ("account-list","work-list","logs-view","settings-view","report"):
                    page.locator(f'.nav-button[data-tab="{tab}"]').click()
                    expect(page.locator("#view-"+tab)).to_be_visible()
                page.locator('.nav-button[data-tab="logs-view"]').click()
                expect(page.locator("#log-status")).to_contain_text("历史日志保留7天")
                expect(page.locator("#log-limit")).to_have_value("1000")

                page.route("**/api/logs?*",lambda route: route.fulfill(json=["2026 ERROR 示例异常"] if "level=ERROR" in route.request.url else ["2026 INFO 示例记录"]))
                with page.expect_response(lambda response:"/api/logs?" in response.url and "limit=2000" in response.url):
                    page.locator("#log-limit").select_option("2000")
                page.locator("#log-level").select_option("ERROR")
                expect(page.locator("#log-view")).to_have_text("2026 ERROR 示例异常")
                expect(page.locator("#log-status")).to_contain_text("1 条")
                page.locator("#log-level").select_option("")
                expect(page.locator("#log-view")).to_have_text("2026 INFO 示例记录")
                page.evaluate("""async()=>{const node=document.querySelector("#log-view").firstChild;
                    await logLoad();
                    if(node!==document.querySelector("#log-view").firstChild)throw Error("unchanged log content rebuilt");}""")
                page.evaluate("""async()=>{const original=request,queries=[];
                    request=async (url,options)=>{if(!url.startsWith("/api/logs?"))return original(url,options);
                      return new Promise((resolve,reject)=>{queries.push({resolve,signal:options.signal});
                        options.signal.addEventListener("abort",()=>reject(new DOMException("Aborted","AbortError")),{once:true});});};
                    try{const first=logLoad();const second=logLoad();
                      if(queries.length!==2||!queries[0].signal.aborted)throw Error("obsolete log read not cancelled");
                      queries[1].resolve(["2026 INFO 最新日志"]);await Promise.all([first,second]);
                      if(document.querySelector("#log-view").textContent!=="2026 INFO 最新日志")throw Error("latest log read lost");
                    }finally{request=original;}}""")
                page.evaluate("""async()=>{const original=request;let signal;
                    request=async (url,options)=>{if(!url.startsWith("/api/logs?"))return original(url,options);
                        signal=options.signal;return new Promise((resolve,reject)=>signal.addEventListener("abort",()=>reject(new DOMException("Aborted","AbortError")),{once:true}));};
                    try{const pending=logLoad();if(document.querySelector("#log-view").getAttribute("aria-busy")!=="true")throw Error("busy state missing");
                        cancelLogRead();await pending;
                        if(!signal.aborted||document.querySelector("#log-view").getAttribute("aria-busy")!=="false")throw Error("log cancellation did not release read");
                    }finally{request=original;}}""")
                page.unroute("**/api/logs?*")
                page.locator('.nav-button[data-tab="settings-view"]').click()
                expect(page.locator("#settings-model")).to_be_visible()
                expect(page.locator("#model-save")).to_be_enabled()
                page.locator("#clear-key").check()
                expect(page.locator("#model-key")).to_be_disabled()
                page.locator("#clear-key").uncheck()
                expect(page.locator("#model-key")).to_be_enabled()
                expect(page.locator("#view-maintenance")).not_to_be_visible()
                page.locator("#settings-tab-maintenance").click()
                expect(page.locator("#view-maintenance")).to_be_visible()
                expect(page.locator("#settings-model")).not_to_be_visible()
                expect(page.locator("#update-stage")).to_have_text("检查并下载")
                expect(page.locator("#version")).not_to_be_empty()
                expect(page.locator("#update-stage")).to_be_enabled()
                expect(page.locator("#update-install")).to_be_disabled()
                expect(page.locator("#update-install")).not_to_be_visible()
                expect(page.locator("#backup-cleanup")).to_be_disabled()
                page.locator("#backup-create").click()
                expect(page.locator("#maintenance-message")).to_contain_text("已备份")
                expect(page.locator("#backup-list tr")).to_have_count(1)
                expect(page.locator("#backup-list tr td")).to_have_count(3)
                expect(page.locator("#backup-list tr td").nth(1)).to_contain_text("手动")
                # Simulate a validated staged package without downloading or installing anything.
                page.evaluate("""()=>{maintenanceManaged=true;stagedFile="fixture.zip";stagedPreferences=updatePreferenceKey();maintenanceButtons(false);}""")
                expect(page.locator("#update-install")).to_be_visible()
                expect(page.locator("#update-install")).to_be_enabled()
                expect(page.locator("#update-stage")).to_have_text("重新检查")
                page.locator("#update-proxy").fill("https://example.invalid")
                expect(page.locator("#update-install")).not_to_be_visible()
                page.locator("#update-proxy").fill("")
                expect(page.locator("#update-install")).to_be_visible()
                page.evaluate("""()=>{maintenanceManaged=false;stagedFile="";stagedPreferences="";maintenanceButtons(false);}""")
                assert page.locator("#maintenance-message").bounding_box()["y"]<page.locator("#backup-list").bounding_box()["y"]
                assert page.evaluate("""()=>{const shell=document.querySelector(".shell"),main=shell.querySelector("main");return Math.abs(main.getBoundingClientRect().top-shell.getBoundingClientRect().top)<=1;}"""), "short desktop page is vertically centered"
                page.screenshot(path=str(out/"settings-maintenance.png"),full_page=True)
                page.route("**/api/network/interfaces",lambda route: route.fulfill(json={"interfaces":[{"host":"172.16.37.253","interface":"en0","default":True}]}))
                page.locator("#settings-tab-network").click()
                expect(page.locator("#settings-network")).to_be_visible()
                expect(page.locator("#network-enabled")).to_be_enabled()
                expect(page.locator("#network-enabled")).not_to_be_checked()
                expect(page.locator("#network-password")).to_be_disabled()
                expect(page.locator("#network-port")).to_have_value(str(server.server_address[1]))
                page.locator("#network-enabled").check()
                expect(page.locator("#network-password")).to_be_enabled()
                expect(page.locator("#network-interface option[value=\"nic:172.16.37.253\"]")).to_have_count(1)
                page.locator("#network-interface").select_option("manual")
                expect(page.locator("#network-host")).to_be_visible()
                page.locator("#network-interface").select_option("nic:172.16.37.253")
                expect(page.locator("#network-host")).not_to_be_visible()
                page.locator("#network-enabled").uncheck()
                page.locator("#network-save").click()
                expect(page.locator("#network-message")).to_contain_text("配置已保存")
                assert page.evaluate("""()=>{const shell=document.querySelector(".shell"),main=shell.querySelector("main");return Math.abs(main.getBoundingClientRect().top-shell.getBoundingClientRect().top)<=1;}"""), "short desktop page is vertically centered"
                page.screenshot(path=str(out/"settings-network.png"),full_page=True)
                # Poll only the visible settings pane; no request while another page is active.
                assert page.evaluate("""async()=>{const original=request;let n=0;request=async (...args)=>{if(args[0]==="/api/network"){n++;return {enabled:false,port:8001};}return original(...args);};try{await networkStatusTick();return n;}finally{request=original;}}""")==1
                # No external sends: only mock the safe local target listing.
                page.route("**/api/notifications",lambda route: route.fulfill(json=[
                    {"name":"测试 A","signed":False,"dm_enabled":True,"platform":"douyin","account":"1"},
                    {"name":"测试 B","provider":"dingtalk","signed":False,"dm_enabled":False,"platform":"","account":""}]))
                expect(page.locator('.sidebar [data-tab="notify-view"]')).to_have_count(0)
                page.get_by_role("group",name="设置分类").get_by_role("button",name="消息通知").click()
                expect(page.locator(".sidebar [aria-current=page]")).to_have_text("系统设置")
                expect(page.locator("#settings-tab-notifications")).to_have_attribute("aria-pressed","true")
                expect(page.locator("#notify-feishu")).to_be_visible()
                assert page.evaluate("""async()=>{const original=request;let n=0;request=async (...args)=>{if(args[0]==="/api/network"){n++;return {enabled:false,port:8001};}return original(...args);};try{await networkStatusTick();return n;}finally{request=original;}}""")==0
                expect(page.locator("#targets input")).to_have_count(2)
                expect(page.locator("#notify-test")).to_be_disabled()
                expect(page.locator("#targets")).to_contain_text("运营账号 A")
                expect(page.locator("#targets")).to_contain_text("测试 B · 钉钉")
                expect(page.locator("#dm-account option")).to_have_count(3)
                page.locator("#notify-config summary").click()
                expect(page.locator("#notify-provider option")).to_have_count(2)
                page.locator("#notify-provider").select_option("dingtalk")
                expect(page.locator("#notify-url")).to_have_attribute("placeholder","https://oapi.dingtalk.com/robot/send?access_token=…")
                page.locator("#notify-provider").select_option("feishu")
                page.locator("#dm-platform").select_option("douyin")
                expect(page.locator("#dm-account option")).to_have_count(2)
                page.evaluate("""()=>{const select=document.querySelector("#dm-account");select.value=select.options[1].value;
                    const node=select.options[1],value=select.value;fillScopeAccounts("dm");
                    if(select.options[1]!==node||select.value!==value)throw Error("unchanged scope select rebuilt");
                    select.value="";}""")
                page.locator("#notify-select-all").click()
                expect(page.locator("#targets input:checked")).to_have_count(2)
                page.locator("#targets input").last.uncheck()
                page.locator("#notify-tab-feishu").click()
                expect(page.locator("#targets input:checked")).to_have_count(1)
                expect(page.locator("#notify-selection")).to_have_text("已选 1 / 2")
                page.locator("#notify-name").fill("保留未保存设置")
                page.locator('.nav-button[data-tab="logs-view"]').click()
                expect(page.locator("#notify-feishu")).to_be_hidden()
                assert not page.evaluate("visibleView('view-notify-view')")
                page.go_back()
                expect(page.locator("#notify-feishu")).to_be_visible()
                expect(page.locator("#notify-name")).to_have_value("保留未保存设置")
                expect(page.locator("#targets input:checked")).to_have_count(1)
                page.go_forward()
                expect(page.locator("#view-logs-view")).to_be_visible()
                page.go_back()
                expect(page.locator("#notify-feishu")).to_be_visible()
                page.locator("#notify-select-none").click()
                expect(page.locator("#notify-test")).to_be_disabled()
                assert not any("/api/notifications/log" in u for u in initial_requests)
                page.locator("#dm-history summary").click()
                expect(page.locator("#dm-history-count")).to_have_text("0 条")
                expect(page.locator("#dm-health")).to_contain_text("待发送 0 条")
                expect(page.locator("#dm-history thead th")).to_have_count(5)
                wait_for_idle(page,"()=>!activePolls.has('dmLog')")
                page.evaluate("""async()=>{const row=document.querySelector("#dm-log tr");
                    await dmLog();
                    if(row!==document.querySelector("#dm-log tr"))throw Error("unchanged push history rebuilt");}""")
                page.locator("#dm-history summary").click()
                page.evaluate("""async()=>{const original=request,accounts=catalogAccounts,at=catalogAccountsAt;
                    catalogAccounts=[];catalogAccountsAt=0;
                    request=async (...args)=>{
                        if(args[0]==="/api/catalog/accounts"){
                            await new Promise(resolve=>setTimeout(resolve,80));
                            return [{id:1,platform:"douyin",alias:"延迟加载账号",nickname:"原昵称"}];
                        }
                        if(args[0]==="/api/comment-inbox/delivery"||args[0]==="/api/interaction-inbox/delivery")
                            return {sent:1,retry:0,failed:0,uncertain:0,rows:[{target:"测试",platform:"douyin",account_id:1,
                                category:"likes",state:"sent",stamp:1700000000,event_time:1700000000,attempts:1}]};
                        return original(...args);
                    };
                    try{
                        await Promise.all([commentDeliveryLoad(),interactionDeliveryLoad()]);
                        for(const id of ["comment-delivery-rows","interaction-delivery-rows"])
                            if(!document.getElementById(id).textContent.includes("延迟加载账号"))
                                throw Error("delivery history rendered before account names");
                    }finally{request=original;catalogAccounts=accounts;catalogAccountsAt=at;}
                }""")
                page.locator("#notify-tab-alert").click()
                expect(page.locator("#notify-alert")).to_be_visible()
                expect(page.locator("#notify-feishu")).not_to_be_visible()
                page.locator("#alert-config summary").click()
                expect(page.locator("#alert-account option")).to_have_count(3)
                assert page.evaluate("""()=>{const shell=document.querySelector(".shell"),main=shell.querySelector("main");return Math.abs(main.getBoundingClientRect().top-shell.getBoundingClientRect().top)<=1;}"""), "short desktop page is vertically centered"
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
                comment_text="请问这款摄像头支持4G吗？\n"+"长评论测试"*35
                page.route("**/api/comment-inbox?*",lambda route:route.fulfill(json={
                    "available":True,"enabled":False,"accounts":[{"id":1,"platform":"douyin","name":"运营账号 A"}],
                    "works":[{"work_id":2,"item_id":"fixture-video","platform":"shipinhao","account_name":"测试账号",
                              "title":"另一件作品","comment_count":1,"local_comment_count":0,"scan_state":"collected"},
                             {"work_id":3,"item_id":"fixture-ks","platform":"kuaishou","account_name":"快手账号",
                              "title":"快手作品","comment_count":3,"local_comment_count":2,"scan_state":"partial","next_due":4102444800}],"has_more":False}))
                page.route("**/api/interaction-inbox?*",lambda route:route.fulfill(json={
                    "enabled":True,"rows":[{"work_id":1,"account_id":1,"comment_id":"fixture-comment","note_id":"fixture-work",
                        "note_title":"作品标题","account_name":"运营账号 A","platform":"douyin","category":"mentions",
                        "actor":"测试评论人","body":comment_text,"event_time":1760000000,"processing":"pending"},
                        {"work_id":2,"account_id":2,"comment_id":"fixture-channel","note_id":"fixture-video",
                         "note_title":"另一件作品","account_name":"测试账号","platform":"shipinhao","category":"mentions",
                         "actor":"","body":"未提供时间的评论","event_time":0,"processing":"history"}],
                    "pending":1,"handled":0,"total":2,"offset":0}))
                page.locator('.nav-button[data-tab="interaction-view"]').click()
                expect(page.locator("#view-interaction-view")).to_be_visible()
                comment_row=page.locator("#interaction-rows .comment-entry").first
                expect(comment_row.locator("td").first).to_have_text(comment_text)
                expect(comment_row.locator("td").nth(1)).to_have_text("测试评论人")
                undated=page.locator("#interaction-rows .comment-entry").nth(1)
                expect(undated.locator(".comment-time")).to_have_text("时间未核实")
                expect(undated.locator(".comment-author")).to_have_text("未知评论人")
                expect(undated.locator(".comment-actions")).to_contain_text("历史")
                page.locator("#comment-checks summary").click()
                work_rows=page.locator("#comment-works tr")
                expect(work_rows.nth(0).locator("td").nth(2)).to_have_text("平台 1 · 本地 0")
                expect(work_rows.nth(0).locator("td").nth(3)).to_have_text("已检查，数量差异待核对")
                expect(work_rows.nth(1).locator("td").nth(2)).to_have_text("平台 3 · 本地 2")
                expect(work_rows.nth(1).locator("td").nth(3)).to_contain_text("部分收取")
                expect(work_rows.nth(1).locator("td").nth(3)).to_contain_text("最早重试")
                expect(work_rows.nth(1).locator("button")).to_be_disabled()
                assert page.evaluate("""async ()=>{
                    const first=document.querySelector('#interaction-rows tr'), last=document.querySelector('#comment-works tr:last-child');
                    await commentsLoad();await interactionLoad();
                    return first===document.querySelector('#interaction-rows tr') && last===document.querySelector('#comment-works tr:last-child');
                }""")
                assert page.evaluate("""()=>{
                    const target=document.createElement('tbody'),rows=document.createElement('tbody');
                    const c={work_id:1,platform:'shipinhao',note_title:'作品',body:'正文',processing:'history',event_time:0};
                    renderInteractionRow(rows,c);
                    if(!rows.textContent.includes('时间未核实'))return false;
                    rows.replaceChildren();
                    renderInteractionRow(rows,{...c,event_time:1760000000,actor:'更新后昵称'});
                    if(rows.textContent.includes('时间未核实') || !rows.textContent.includes('更新后昵称'))return false;
                    const item={platform:'kuaishou',work_id:3,item_id:'test',scan_state:'partial',next_due:4102444800};
                    const now=Date.now;
                    try{
                        renderCommentWorks(target,[item]);
                        if(!target.querySelector('button').disabled)return false;
                        Date.now=()=>4102444801000;
                        renderCommentWorks(target,[item]);
                        return !target.querySelector('button').disabled && !target.textContent.includes('最早重试');
                    }finally{Date.now=now;}
                }""")
                expect(page.locator("#interaction-status")).to_contain_text("不计入新消息")
                expect(page.locator("#view-interaction-view .comment-table th").first).to_have_text("评论与通知内容")
                expect(comment_row.locator(".comment-actions button").first).to_have_text("回复")
                assert comment_row.locator(".comment-content").evaluate("(node)=>node.scrollWidth<=node.clientWidth+1"), "comment text overflows"
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "comment mobile page overflows"
                page.screenshot(path=str(out/"comments-content-first-mobile.png"),full_page=True)
                page.set_viewport_size({"width":1280,"height":900})
                expect(comment_row.locator(".comment-content")).to_be_visible()
                assert comment_row.locator(".comment-content").bounding_box()["x"] < comment_row.locator(".comment-work").bounding_box()["x"]
                page.screenshot(path=str(out/"comments-content-first-desktop.png"),full_page=True)
                page.set_viewport_size({"width":390,"height":844})
                expect(page.locator("#location-title")).to_have_text("评论与互动")
                expect(page.locator("#view-notify-view")).not_to_be_visible()
                expect(page.locator("#view-inbox-view")).not_to_be_visible()
                expect(page.locator("#interaction-platform")).to_be_visible()
                expect(page.locator("#interaction-refresh")).to_be_visible()
                page.route("**/api/interaction-inbox?*",lambda route:route.fulfill(json={
                    "enabled":True,"accounts":[{"id":5,"platform":"xhs","name":"运营账号"},{"id":6,"platform":"douyin","name":"抖音测试账号"}],
                    "source_status":[{"platform":"douyin","state":"count_only"},{"platform":"xhs","state":"list_seen"}],
                    "unread_snapshots":[{"platform":"douyin","account_id":6,"account_name":"抖音测试账号","category":"unreadCount","count":4,"stamp":1760000000}],
                    "rows":[{"platform":"xhs","account_id":5,"account_name":"运营账号",
                        "category":"mentions","body":"测试互动正文","actor":"客户","title":"评论了你的笔记",
                        "note_title":"作品标题","event_time":1760000000,"received_at":1760000012,"event_id":"native-1","note_id":"fixture-work","comment_id":"native-comment"}],"observations":[],"has_more":False,"pending":1,"handled":0,"total":1,"offset":0}))
                page.route("**/api/interaction-inbox/draft",lambda route:route.fulfill(json={
                    "target":{"platform":"xhs","account_id":5,"account_name":"运营账号","work_id":7,"item_id":"fixture-work",
                        "comment_id":"native-comment","event_id":"native-1","text":"测试互动正文","user_nickname":"客户","title":"作品标题"},
                    "draft":"本地回复草稿"}))
                page.locator('.nav-button[data-tab="interaction-view"]').click()
                expect(page.locator("#interaction-rows")).to_contain_text("测试互动正文")
                clock=page.locator("#interaction-rows tr").first.locator("td").nth(5)
                expect(clock).to_have_attribute("title",re.compile("通知接收 .*相隔 12 秒"))
                expect(clock).not_to_contain_text("通知接收")
                expect(page.locator("#interaction-auto")).to_be_checked()
                expect(page.get_by_role("region",name="抖音作品评论",include_hidden=True)).to_have_count(0)
                expect(page.locator("#interaction-work-rows")).to_have_count(0)
                expect(page.locator("#interaction-status")).to_contain_text("本页 1 条")
                expect(page.locator("#interaction-sources")).not_to_be_visible()
                page.locator("#view-interaction-view summary").filter(has_text="接收状态").click()
                expect(page.locator("#interaction-sources")).to_contain_text("仅有未读计数，尚无通知明细")
                expect(page.locator("#interaction-unread")).to_contain_text("抖音 · 抖音测试账号")
                expect(page.locator("#interaction-unread")).to_contain_text("全部未读")
                expect(page.locator("#interaction-page")).to_have_text("第1页 / 1页 · 1条")
                with page.expect_response(lambda response:"/api/interaction-inbox?" in response.url and "state=pending" in response.url):
                    page.locator("#interaction-state").select_option("pending")
                wait_for_idle(page,"()=>!interactionPending")
                expect(page.locator("#interaction-status")).to_contain_text("待处理 1")
                row=page.locator("#interaction-rows tr").first
                # The 390px view must read as message cards, not isolated characters
                # squeezed into seven table columns; hidden headers still label desktop.
                assert row.locator(".comment-content").bounding_box()["width"]>row.bounding_box()["width"]*0.83
                expect(row.locator(".comment-actions button").first).to_be_visible()
                page.locator("#interaction-select-page").check()
                expect(page.locator("#interaction-selection")).to_have_text("已选1条")
                expect(page.locator("#interaction-batch-done")).to_be_enabled()
                row.evaluate("(node)=>node.dataset.refreshProbe='retained'")
                with page.expect_response(lambda response:"/api/interaction-inbox?" in response.url):
                    page.locator("#interaction-refresh").click()
                wait_for_idle(page,"()=>!interactionPending")
                expect(row).to_have_attribute("data-refresh-probe","retained")
                expect(page.locator("#interaction-select-page")).to_be_checked()
                page.locator("#interaction-select-page").uncheck()
                expect(page.locator("#interaction-batch-done")).to_be_disabled()
                page.locator("#interaction-rows").get_by_role("button",name="回复草稿").click()
                expect(page.locator("#comment-reply-panel")).to_be_visible()
                expect(page.locator("#comment-draft-content")).to_have_value("本地回复草稿")
                page.locator("#comment-draft-close").click()
                # Each MediaHub top-level page must remain navigable at phone width.
                for tab in ("account-list","work-list","inbox-view","interaction-view","logs-view","settings-view"):
                    page.locator(f'.nav-button[data-tab="{tab}"]').click()
                    expect(page.locator(f"#view-{tab}")).to_be_visible()
                    expect(page.locator(f'.nav-button[data-tab="{tab}"]')).to_have_attribute("aria-current","page")
                    page.screenshot(path=str(out/f"{tab}-mobile.png"),full_page=True)
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), f"{tab} mobile page overflows"
                # Every old notification link opens the same embedded form after a fresh load.
                base="http://127.0.0.1:"+str(server.server_address[1])
                for suffix in ("?view=notify-view","#view-notify-view","#settings/notifications"):
                    page.goto(base+"/"+suffix)
                    expect(page.locator("#view-settings-view #view-notify-view")).to_be_visible()
                    expect(page.locator("#settings-tab-notifications")).to_have_attribute("aria-pressed","true")
                    expect(page.locator(".sidebar [aria-current=page]")).to_have_text("系统设置")
                    expect(page.locator("#notify-feishu")).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                # Simulate a caller with the old programmatic tab identifier.
                page.evaluate("go('notify-view')")
                expect(page.locator("#notify-feishu")).to_be_visible()
                assert not errors, errors
                lan_smoke(browser,root)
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


async def creator_report_smoke():
    """Exercise the guarded reader end-to-end with all browser traffic served locally."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock,AsyncMock
    from playwright.async_api import async_playwright
    from mediahub.report_insights import ORIGIN, HOME, read_creator
    item="1234567890123456789"
    work=ORIGIN+"/creator-micro/work-management/work-detail/"+item+"?enter_from=content"
    home="""<meta charset=utf-8><div>抖音号：owner</div>
    <section><div>数据概览</div><button aria-selected=true>近7天</button>
    <div><div>播放量</div><div>1,980</div><div>较前7日 +399</div></div>
    <div><div>主页访问量</div><div>126</div></div>
    <div><div>作品评论</div><div>0</div></div><div><div>净增粉丝</div><div>-2</div></div></section>
    <section><div>其他趋势图</div><div>2026-12-14 至 2026-12-20</div></section>
    <section hidden><button>上周</button><div>播放量 777</div></section>"""
    detail="""<meta charset=utf-8><div id="garfish_app_for_creator_mono_pc_test">
    <div hidden><button>流量分析</button></div><button>展开更多</button>
    <div role="tablist"><button role="tab" aria-selected="false" aria-controls="stats"
      onclick="this.setAttribute('aria-selected','true');stats.hidden=false;overview.hidden=true">流量分析</button></div>
    <div id="overview">播放量 3521</div>
    <div role="tabpanel" id="stats" hidden>
    <div><div><span>4.26</span><span>％</span></div><div>完播率</div></div>
    <div><div>平均播放时长</div><div>10</div><div>秒</div></div>
    <div><div>31.55%</div><div>2 s 跳出率</div></div>
    <button onclick="stats.innerHTML='<div>额外流量</div><div>DOU+投放</div><div>2,409</div><div>次播放</div>'">展开更多</button>
    </div></div>"""
    async with async_playwright() as pw:
        browser=await pw.chromium.launch()
        try:
            page=await browser.new_page(service_workers="block")
            seen=[]
            async def intercept(route):
                url=route.request.url
                seen.append(url)
                if url not in (ORIGIN+HOME,work):
                    await route.abort()
                    return
                await route.fulfill(status=200,content_type="text/html; charset=utf-8",
                                    body=home if url==ORIGIN+HOME else detail)
            await page.route("**/*",intercept)
            account=SimpleNamespace(platform="douyin",status="active",storage_state=True,
                                    douyin_id="owner",login_revision=1)
            db=Mock()
            db.get.return_value=account
            async def guard(a,k,f,fn,**kwargs):
                return await fn()
            runtime=Mock(open_browsers={})
            runtime.engine.risk.preflight.return_value=SimpleNamespace(allowed=True)
            runtime.engine.guarded_read_pair=guard
            runtime.browser.new_page=AsyncMock(return_value=page)
            runtime.browser.finish_page=AsyncMock()
            leases=Mock()
            leases._lease_is_alive.return_value=False
            result=await read_creator(1,dict(revision=1,start="2026-12-14",last="2026-12-20",items=[item]),
                                      runtime,lambda:nullcontext(db),None,leases,"light")
            assert seen==[ORIGIN+HOME,work],seen
            assert result.get("home")=={} and result.get("rolling",{}).get("fields")==dict(
                plays=1980,plays_change=399,visits=126,comments=0,net_followers=-2),result
            assert result.get("details",{}).get(item)==dict(plays=3521,average_seconds=10,completion_pct=4.26,
                    bounce_pct=31.55,dou_plus=2409),result
            from mediahub.report_insights import _CARD_PROBE,panel_labels
            await page.set_content("""<div><section>趋势图<button>近7天</button></section>
                <section>作品累计<div>播放量</div>900<div>主页访问量</div>12</section></div>""")
            evidence=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert not evidence.get("period") and not evidence.get("cards"),evidence
            from mediahub.report_analytics import overview_panel
            tabs="""<div role="tablist"><button role="tab" aria-selected="true" aria-controls="summary">近7天</button>
                <button role="tab" aria-selected="false">近30天</button></div>"""
            metrics="""<a href="/detail"><span>播放量</span><b>1,980</b></a>
                <div><span>主页访问量</span><b>126</b></div>"""
            radio="""<section><div role="radiogroup">
                <button role="radio" aria-checked="false">昨日</button>
                <button role="radio" aria-checked="true"><span>近7天</span></button>
                <button role="radio" aria-checked="false">本周</button>
                <button role="radio" aria-checked="false">近30天</button></div>"""+metrics+"</section>"
            for html,expect in (
                (radio,True),
                ('<section role="group"><h3>数据概览（近7天）</h3>'+metrics+'</section>',True),
                ('<div role="group"><button aria-pressed="true" aria-controls="hot">上周</button></div>'
                 '<div role="tabpanel" id="hot"><h3>热门作品</h3>'+metrics+'</div>',False),
                (radio.replace('aria-checked="false"','aria-checked="true"',1),False),
                (radio.replace('aria-checked="false"','',1),False),
                (tabs+'<section id="summary" role="tabpanel">'+metrics+"</section>",True),
                ("<section><h3>数据概览（过去 7 天）</h3>"+metrics+"</section>",True),
                ("<section><h3>近7天数据概览</h3>"+metrics+"</section>",True),
                (tabs.replace('aria-selected="false"','aria-selected="true"')+
                    '<section id="summary" role="tabpanel">'+metrics+"</section>",False),
                (tabs+'<section id="summary" role="tabpanel"><h2>热门作品</h2>'+metrics+"</section>",False)):
                await page.set_content(html)
                evidence=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                calendar,rolling=overview_panel(evidence,"2026-12-14","2026-12-20","上周")
                assert not calendar and rolling==({"plays":1980,"visits":126} if expect else {}),evidence
            # Same structural counters as the 790 diagnostic. Never combine
            # one chart's date with another panel's statistics.
            cards=[["播放量","播放量较前7日"],["主页访问量","新增粉丝","净增粉丝"],
                   ["作品点赞","作品分享"],["作品评论","作品收藏"]]
            def cells(labels):
                return "".join(f"<div><span>{label}</span><b>12</b></div>" for label in labels)
            grouped='<section><h2>账号数据概览</h2>'+''.join(
                '<article><span>过去7天</span>'+cells(labels)+'</article>' for labels in cards)+'</section>'
            nested=('<section><h2 id="acct">账号数据概览</h2>'
                    '<header><div><span><em>过去7天</em></span></div></header>'
                    '<section aria-labelledby="acct">'+''.join(map(cells,cards))+'</section></section>')
            for html,nodes in ((grouped,4),(nested,1)):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert (len(probe["labels"]),probe["markers"],probe["periods"],probe["distinctNodes"])==(9,4,1,nodes),probe
                cal,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
                assert not cal and rolling.get("plays")==rolling.get("visits")==12 and probe["grouped"],probe
            for html in (nested.replace('账号数据概览','同行对比'),grouped.replace('过去7天','近30天',1),
                         grouped.replace('<span>过去7天</span>','',1),nested+nested,
                         nested.replace('<header>','<header><div>趋势图</div>')):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            # 791: nine labels, four nested date hits, two visible
            # markers. Neither subsection has a standalone heading.
            def cluster(labels):
                return ('<section><header><span>近7天</span></header>'+''.join(
                    f'<article><div>{name}</div><b>12</b><div>较前7日 +3</div></article>'
                    for name in labels)+'</section>')
            split='<div>'+cluster(cards[0]+cards[1])+cluster(cards[2]+cards[3])+'</div>'
            await page.set_content(split)
            probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert (len(probe["labels"]),probe["markers"],probe["periods"],probe["distinctNodes"])==(9,4,1,2),probe
            assert probe.get("comparisonGroup") and probe["summaryMask"]==63 and probe["compared"]==6,probe
            calendar,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
            assert not calendar and all(rolling[k]==12 for k in ("plays","visits","likes","shares","comments","net_followers")),probe
            marker='<header><span>近7天</span></header>'
            shifted=split.replace(marker,'').replace('<section>','<section>'+marker*2,1)
            cumulative=shifted.replace('</section><section>','</section><section><h3>全部时间</h3>').replace("作品点赞</div><b>12","作品点赞</div><b>999")
            for html in (shifted,cumulative,split.replace("较前7日","昨日"),split.replace("近7天","近30天",1),split+split,
                         split.replace("净增粉丝","总粉丝"),split.replace("<section>","<section>热门作品",1),
                         split.replace("<header>",'<header aria-selected="false">',1),
                         split.replace("<header><span>近7天</span></header>","<figure>近7天</figure>")):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            # The live 792 probe found all six fields, two rolling
            # headers and no shared comparison strip (9 labels / 4 hits).
            individual=split.replace("<div>较前7日 +3</div>","")
            await page.set_content(individual)
            probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert (len(probe["labels"]),probe["markers"],probe["distinctNodes"],probe["summaryMask"])==(9,4,2,63),probe
            assert (probe["compared"],probe["bound"],len(probe["cards"]))==(0,6,6),probe
            calendar,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
            assert not calendar and rolling==dict.fromkeys(("plays","visits","likes","comments","shares","net_followers"),12),probe
            for html in (individual.replace(marker,"",1),individual.replace("近7天","近30天",1),
                         individual+individual,individual.replace(marker,"<figure>近7天</figure>"),
                         individual.replace("作品点赞","累计作品点赞"),individual.replace("<header>",'<header aria-hidden="true">',1)):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            # Two sibling displays of the same account summary can
            # overlap. The six values must agree, never add the copies.
            picker='<div><strong><span>近7天</span></strong><a>查看详情</a></div>'
            mirrors=('<div>'+cluster(cards[0]+cards[1]+cards[2])+
                     cluster(["播放量","净增粉丝"]+cards[2]+cards[3])+'</div>')
            mirrors=mirrors.replace(marker,picker).replace("<div>较前7日 +3</div>","")
            await page.set_content(mirrors)
            probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert (len(probe["labels"]),probe["markers"],probe["distinctNodes"],probe["summaryMask"])==(9,4,2,63),probe
            assert (probe["compact"],probe["bound"],probe["layout"]["repeat"],len(probe["cards"]))==(10,10,4,6),probe
            calendar,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
            assert not calendar and rolling==dict.fromkeys(("plays","visits","likes","comments","shares","net_followers"),12),probe
            for html in (mirrors.replace("播放量</div><b>12","播放量</div><b>120",1),
                         mirrors.replace("近7天","近30天",1),mirrors.replace(picker,"",1),
                         mirrors.replace("查看详情","同行对比",1),mirrors.replace("查看详情","作品详情",1),
                         mirrors.replace("<section>",'<section aria-label="热门作品">',1),
                         mirrors.replace("</section><section>","</section><hr><section>"),
                         mirrors.replace("<strong>",'<strong aria-hidden="true">',1),
                         mirrors.replace("近7天","昨日",1),mirrors+mirrors):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            # Six metrics in a date-free section, plus four unrelated
            # metrics under a second period selector. Use only the six.
            core=''.join(map(cells,cards))
            other=('<section>'+picker+'热门作品'+
                   cells(["播放量","作品点赞","作品分享","作品评论"]).replace(">12<",">900<")+'</section>')
            owner='<div>'+picker+'<section>'+core+'</section></div>'
            await page.set_content(owner+other)
            probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert (probe["compact"],probe["layout"]["region"],probe["layout"]["scope"])==(10,6,4),probe
            assert probe["layout"]["section"]==3 and probe["bound"]==6,probe
            calendar,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
            assert not calendar and rolling==dict.fromkeys(("plays","visits","likes","comments","shares","net_followers"),12),probe
            for html in (owner.replace(picker,""),owner.replace("查看详情","历史累计"),owner.replace("查看详情","视频详情"),
                         owner.replace("查看详情","未知区域"),owner.replace("</a></div>","</a></div><hr>"),
                         owner.replace(picker,'<figure>'+picker+'</figure>'),owner.replace(picker,picker*2),
                         owner.replace("净增粉丝","作品评论"),owner.replace("作品点赞","累计作品点赞"),
                         owner.replace("<section>",'<section aria-label="同行对比">'),
                         owner.replace("<section>",'<section><h3>其他账号</h3>'),owner+owner):
                await page.set_content(html+other)
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            # Home has a latest-work block before the tab bar and an
            # independent income period afterwards. Neither owns the panel.
            combo='<div role="combobox" aria-expanded="false"><span>时间</span><span>近7日</span></div>'
            overview=('<div><div role="tablist"><button id="summary-tab" role="tab" aria-selected="true" '
                      'aria-controls="summary">账号总览</button><button role="tab">近期作品</button>'
                      '<button role="tab">直播数据</button></div>'+combo+
                      '<div id="summary" role="tabpanel" aria-labelledby="summary-tab">'+
                      ''.join(f'<div><span>{k}</span><b>{v}</b><p>较前7日 -3</p></div>' for k,v in
                              zip(("播放量","主页访问量","作品点赞","作品分享","作品评论","净增粉丝"),
                                  (2345,92,17,9,4,0)))+'</div></div>')
            def desktop(fragment):
                return ('<div>数据中心<div>最新作品'+cells(["播放量","点赞量","分享量","评论量"])+
                        '</div>'+fragment+'<section>收入变现<div><span>近7日</span></div></section></div>')
            for html in (overview,overview.replace(' aria-controls="summary"',''),
                         overview.replace(' aria-labelledby="summary-tab"','')):
                await page.set_content(desktop(html))
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                calendar,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
                assert not calendar and probe["layout"]["time"]==1 and rolling==dict(
                    plays=2345,plays_change=-3,visits=92,likes=17,shares=9,comments=4,net_followers=0),probe
            for html in (overview.replace('aria-selected="true"','aria-selected="false"'),
                         overview.replace("账号总览","近期作品"),overview.replace(combo,""),
                         overview.replace('aria-controls="summary"','aria-controls="different"'),
                         overview.replace('aria-labelledby="summary-tab"','aria-labelledby="another"'),
                         overview.replace(combo,combo*2),overview.replace("时间","收入"),
                         overview.replace(combo,'<section aria-label="直播筛选">'+combo+'</section>'),
                         overview.replace(' aria-controls="summary"','').replace(' aria-labelledby="summary-tab"',''),
                         overview.replace(combo,combo+'<div role="tablist"><button role="tab" aria-controls="summary">其他</button></div>'),
                         overview.replace("作品分享","作品评论"),overview+overview):
                await page.set_content(desktop(html))
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            stamp='数据中心 统计周期：2025.02.10-2025.02.16 （每天12点更新）'
            await page.set_content('<section>'+stamp+overview+'</section><div>收入变现 近7日</div>')
            probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert probe.get("window")==["2025-02-10","2025-02-16"],probe
            calendar,rolling=overview_panel(probe,"2025-02-10","2025-02-16","上周")
            assert calendar["plays"]==2345 and not rolling
            await page.set_content('<section>'+stamp+stamp+overview+'</section>')
            probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
            assert not probe.get("window"),probe
            # Plain semantic sections and panels wrapped by the tab UI
            # can still prove the exact six-card desktop comparison strip.
            plain=overview.replace(' role="tabpanel" aria-labelledby="summary-tab"','').replace(
                '<div id="summary">','<section id="summary">').replace('</div></div></div>','</div></section></div>')
            assert '<section id="summary">' in plain
            for sample in (plain,plain.replace(' aria-controls="summary"',''),
                           overview+'<div hidden><div id="summary"></div><div id="summary-tab"></div></div>'):
                await page.set_content(desktop(sample))
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                calendar,rolling=overview_panel(probe,"2026-12-14","2026-12-20","上周")
                assert not calendar and probe["layout"]["strip"]==1 and rolling["plays"]==2345,probe
            for sample in (plain.replace('aria-controls="summary"','aria-controls="elsewhere"'),
                           plain.replace("较前7日","较昨日",1),plain.replace("近期作品","其他数据"),
                           plain.replace(combo,'<section aria-label="直播筛选">'+combo+'</section>'),
                           plain.replace("作品分享","作品评论"),plain.replace(combo,combo*2),
                           plain.replace("作品点赞","作品点赞累计"),plain.replace("直播数据","收入变现")):
                await page.set_content(desktop(sample))
                probe=await page.evaluate(_CARD_PROBE,dict(home=True,labels=panel_labels(True)))
                assert overview_panel(probe,"2026-12-14","2026-12-20","上周")==({},{}),probe
            from mediahub.report_analytics import traffic_cards
            for title,header,value,expected in (("流量来源","播放量","2,409",2409),("流量来源","占比","24",None),
                    ("额外流量","金额","12",None),("流量来源","播放量","24%",None),("额外流量","播放量","0",0),
                    ("同类作品平均流量来源","播放量","2,409",None)):
                await page.set_content(f"""<div role="tab" aria-selected="true" aria-controls="traffic">流量分析</div>
                    <div id="traffic" role="tabpanel"><h3>{title}</h3><table><tr><th>来源</th><th>{header}</th><th>占比</th></tr>
                    <tr><td>DOU+投放</td><td>{value}</td><td>3.4%</td></tr></table></div>""")
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert traffic_cards(probe["panel"],probe["cards"]).get("dou_plus")==expected,probe
            linked_tab='<div id="source-tab" role="tab" aria-selected="true">流量分析</div>'
            linked_pane=('<div id="source-panel" role="tabpanel" aria-labelledby="source-tab">'
                         '<h3>流量来源</h3><table><tr><th>来源</th><th>播放量</th></tr>'
                         '<tr><td>DOU+投放</td><td>321</td></tr></table></div>')
            await page.set_content(linked_tab+linked_pane)
            probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
            assert probe["paneId"]=="source-panel" and traffic_cards(probe["panel"],probe["cards"])["dou_plus"]==321,probe
            anonymous=linked_pane.replace(' id="source-panel"','').replace("流量来源","来源分布")
            for html,expected in ((linked_tab+anonymous,321),(linked_tab+anonymous.replace("321","7%"),None),
                                  (linked_tab+anonymous*2,None),(linked_tab+anonymous.replace("source-tab","other"),None)):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                if expected is not None:
                    assert probe.get("activePane") and not probe.get("paneId"),probe
                assert traffic_cards(probe.get("panel",""),probe.get("cards",[])).get("dou_plus")==expected,probe
            for html in (linked_tab+linked_pane+linked_pane.replace("source-panel","second"),
                         linked_tab.replace('role=', 'aria-controls="source-panel" role=')+linked_pane.replace("source-tab","other"),
                         linked_tab.replace('true','false')+linked_pane):
                await page.set_content(html)
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert probe.get("inactive") and not probe.get("cards"),probe
            shell='<div id="garfish_app_for_creator_mono_pc_1"><div>'
            tabs=('<div role="tablist"><div role="tab" aria-selected="false">作品概览</div>'
                  '<div role="tab" aria-selected="true">流量分析</div></div>')
            source=('<section><h3>流量来源</h3><table><tr><th>来源</th><th>播放量</th><th>占比</th></tr>'
                    '<tr><td>DOU+投放</td><td>321</td><td>7%</td></tr></table></section>')
            for content,expected in ((tabs+source,321),
                                     (tabs+source.replace("<section><h3>流量来源</h3>",'<section aria-label="流量来源">'),321),
                                     (tabs+source.replace("321","7%"),None),
                                     (tabs+source.replace("<section>",'<section aria-labelledby="other">'),None),
                                     (tabs.replace("true","false")+source,None),
                                     (tabs+source.replace("流量来源","同类作品流量来源"),None),
                                     (tabs+source+source,None)):
                await page.set_content(shell+content+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                if expected is not None:
                    assert all(probe.get(k) for k in ("activePane","sourceVisible","playColumn","paidRow","paidShare")),probe
                assert traffic_cards(probe.get("panel",""),probe.get("cards",[])).get("dou_plus")==expected,probe
            # A selected traffic view can be a flat set of metric cards
            # and a separate paid-source section with no tabpanel at all.
            metrics=('<section><div><b>平均播放时长</b><div>10秒</div></div>'
                     '<div><b>完播率</b><div>12%</div></div>'
                     '<div><b>2s跳出率</b><div>30%</div></div></section>')
            paid='<section><h3>额外流量</h3><div>DOU+投放 321次播放</div></section>'
            compact='<div><span>DOU+投放</span><strong>2,409</strong><span>次播放</span></div>'
            for content,seconds,boost in ((tabs+metrics+paid,10,321),
                                           (tabs+metrics+compact,10,2409),
                                           (tabs+metrics+compact.replace("2,409","0"),10,0),
                                           (tabs+metrics+compact+compact,10,None),
                                           (tabs+metrics+compact.replace("次播放","%"),10,None),
                                           (tabs+metrics+'<section>同类作品'+compact+'</section>',10,None),
                                           (tabs+metrics+'<aside>'+compact+'</aside>',10,None),
                                           (tabs+metrics+paid.replace("321次播放","7%"),10,None),
                                           (tabs+metrics+paid+paid,10,None),
                                           (tabs+metrics+paid.replace("额外流量","同类作品额外流量"),10,None),
                                           (tabs+metrics+'<aside>DOU+投放 999次播放</aside>',10,None),
                                           (tabs+metrics+metrics+paid,None,None),
                                           (tabs.replace("true","false")+metrics+paid,None,None),
                                           (tabs+'<div role="tabpanel" aria-labelledby="other">'+metrics+paid+'</div>',None,None)):
                await page.set_content(shell+content+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert bool(probe.get("flatTraffic"))==(seconds is not None),probe
                if seconds:
                    parsed=traffic_cards(probe["panel"],probe["cards"])
                    assert parsed.get("average_seconds")==seconds and parsed.get("dou_plus")==boost,(parsed,probe)
            # Two nested source headings can describe one physical row.
            outer='<article><h3>流量来源</h3>'
            inner='<section><div>额外流量</div><div>DOU+投放</div><span>2,409次播放</span></section>'
            nested=outer+inner+'</article>'
            for block,expected in ((nested,2409),(nested.replace("2,409","0"),0),
                                   (nested.replace("额外流量","额外流量<i aria-hidden='true'></i>"),2409),
                                   (outer+'<div aria-hidden="true">图表提示</div>'+inner+'</article>',2409),
                                   ('<h3>播放趋势</h3>'+nested,2409),
                                   ('<h3>其他栏目</h3>'+nested,None),
                                   (outer+'<aside>提示</aside>'+inner+'</article>',2409),
                                   (nested.replace("2,409次播放","<span hidden>5次播放</span>2,409次播放"),None),
                                   (outer+'<div>来源分布'+inner+'</div></article>',2409),
                                   (nested.replace("次播放","%"),None),(nested.replace("次播放","元"),None),
                                   (nested.replace("2,409","2 409"),None),
                                   (nested.replace("<section>",'<section data-work-id="other">'),None),
                                   ('<div>其他作品</div>'+nested,None),
                                   (nested+nested,None),(nested+nested.replace("2,409","12"),None),
                                   (outer+'<div>DOU+投放 5次播放</div>'+inner+'</article>',None)):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert traffic_cards(probe["panel"],probe["cards"]).get("dou_plus")==expected,(block,probe)
                if expected is not None:
                    assert probe.get("paidBinding") in ("nested","nested_row") and probe.get("sourceVisible"),probe
            # The frequency switch and comparison dates belong to the
            # intervening chart. They must never be used as the play count.
            chart=('<section><h3>播放量趋势</h3><div role="tablist"><span role="tab">近7天</span>'
                   '<span role="tab">近30天</span></div><canvas></canvas><div>对比7日 16%</div></section>')
            for block,expected in ((chart+nested,2409),
                                   (chart.replace("h3","div")+nested,2409),
                                   ('<div style="display:contents">其他作品</div>'+nested,None),
                                   ('<div style="display:contents">'+nested+'</div>',2409),
                                   ('<section><h3>观众留存分析</h3><svg width="60" height="20"></svg>今日</section>'+nested,2409),
                                   (chart.replace("近30天","其他作品")+nested,None),
                                   (chart.replace("近30天","同类作品")+nested,None),
                                   (chart.replace("近30天","订单金额")+nested,None),
                                   (chart.replace("播放量趋势","其他栏目")+nested,None),
                                   (chart.replace("<canvas></canvas>","")+nested,None),
                                   (chart.replace("<section>",'<section data-item-id="foreign">')+nested,None),
                                   (chart+'<div style="display:contents">其他作品</div>'+nested,None),
                                   (chart+'<div aria-label="其他账号">'+nested+'</div>',None),
                                   (chart+nested.replace("2,409次播放","349元"),None),
                                   (chart+nested.replace("2,409次播放","19%"),None),
                                   (chart+nested.replace("额外流量","播放来源"),None),
                                   (chart+nested+nested,None)):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert traffic_cards(probe["panel"],probe["cards"]).get("dou_plus")==expected,(block,probe)
            paid_list='<dl><dt>DOU+投放</dt><dd>2,409 次播放</dd></dl>'
            paid_metric='<div><span>DOU+带来的播放量</span><b>2,409</b></div>'
            for block,expected in ((paid_list,2409),(paid_metric,2409),
                                   ('<article>'+paid_list+'<button>了解详情</button></article>',2409),
                                   ('<article><b>2,409次播放</b><span>DOU+投放</span></article>',2409),
                                   (paid_list.replace("2,409","0"),0),
                                   (paid_list.replace("2,409","2 409"),None),
                                   (paid_metric.replace("2,409","2 409"),None),
                                   (paid_metric.replace("2,409","20%"),None),
                                   (paid_list.replace("次播放","元"),None),
                                   (paid_list.replace("次播放",""),None),(paid_list*2,None),
                                   (paid_list.replace("<dd>","<dd hidden>"),None),
                                   ('<section data-work-id="other">'+paid_metric+'</section>',None),
                                   ('<section>同类作品'+paid_metric+'</section>',None),
                                   ('<div>其他作品</div>'+paid_metric,None),
                                   ('<h3>其他作品</h3>'+compact,None),
                                   ('<div>同类作品</div>'+paid,None),
                                   ('<h3>其他作品</h3>'+paid_list,None),
                                   ('<section aria-label="对标">'+paid_list+'</section>',None),
                                   ('<button>'+paid_list+'</button>',None),
                                   ('<div><section>DOU+播放量</section><section>2,409</section></div>',None),
                                   (paid_list.replace("次播放","次播放<button>投放</button>"),None),
                                   ('<section><div role="tab">别的作品</div>'+paid_list+'</section>',None),
                                   ('<aside>'+paid_list+'</aside>',None)):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert traffic_cards(probe["panel"],probe["cards"]).get("dou_plus")==expected,(block,probe)
                if expected is not None:
                    assert probe.get("paidBinding")=="paired" and probe.get("paidRow"),probe
            inline='<section>额外流量：DOU+投放 2,409 次播放</section>'
            for block,expected in ((inline,2409),(inline.replace("2,409","0"),0),
                                   (inline.replace("2,409","2 409"),None),(inline.replace("次播放","元"),None),
                                   (inline.replace("次播放","%"),None),(inline*2,None),
                                   (inline.replace("额外流量","同类作品额外流量"),None),
                                   (inline.replace("<section>",'<section data-work-id="other">'),None),
                                   ('<div>其他作品</div>'+inline,None)):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert probe["sourceMarker"] and probe["paidMarker"],probe
                assert traffic_cards(probe["panel"],probe["cards"]).get("dou_plus")==expected,probe
            # Flat creator views can place a lazy title after a separate trend.
            for trend,attrs,extra,allowed in (("播放趋势","","",True),("其他作品","","",False),
                    ("播放趋势",'data-item-id="other"',"",False),("播放趋势","","<h3>流量来源</h3>",False)):
                lazy='<section '+attrs+' style="margin-top:150vh;height:800px"><div><h3>流量来源</h3></div>'+extra+'</section>'
                await page.set_content(shell+tabs+metrics+"<section><h3>"+trend+"</h3></section>"+lazy+"</div></div>")
                await page.evaluate("window.scrollTo(0,0)")
                options=dict(home=False,traffic=True,labels=panel_labels(False),reveal=True)
                probe=await page.evaluate(_CARD_PROBE,options)
                assert bool(probe.get("sourceRevealed"))==allowed and not probe.get("paidRow"),probe
                if allowed:
                    await page.evaluate("s=>document.querySelector('section:last-child').insertAdjacentHTML('beforeend',s)",paid)
                    sample=await page.evaluate(_CARD_PROBE,dict(options,reveal=False))
                    assert traffic_cards(sample["panel"],sample["cards"]).get("dou_plus")==321,sample
            # A delayed card becomes visible only inside the selected work
            # and only when the reader explicitly requests a single reveal.
            for attrs,label,allowed in (('',"额外流量",True),('',"额外流量 加载中…",True),
                                        ('',"其他作品 加载中",False),('data-work-id="other"',"额外流量",False),
                                        ('aria-label="同类作品"',"额外流量",False)):
                lazy='<section style="margin-top:150vh;height:120px" '+attrs+'>'+label+'</section>'
                await page.set_content(shell+tabs+metrics+lazy+'</div></div>')
                await page.evaluate("window.scrollTo(0,0)")
                options=dict(home=False,traffic=True,labels=panel_labels(False))
                before=await page.evaluate(_CARD_PROBE,options)
                assert not before.get("sourceRevealed") and not await page.evaluate("window.scrollY")
                probe=await page.evaluate(_CARD_PROBE,dict(options,reveal=True))
                assert bool(probe.get("sourceRevealed"))==bool(await page.evaluate("window.scrollY"))==allowed,probe
                if allowed:
                    await page.evaluate("s=>document.querySelector('section:last-child').outerHTML=s",inline)
                    final=await page.evaluate(_CARD_PROBE,options)
                    assert traffic_cards(final["panel"],final["cards"]).get("dou_plus")==2409,final
            shares=('<section><h3>流量来源分析</h3><div>推荐页 75%</div><div>搜索 25%</div></section>')
            for block,confirmed in ((shares,True),(shares.replace('h3','div'),True),(shares.replace("搜索","推荐"),False),
                                    (shares.replace("<h3>流量来源分析</h3>","<header><span>流量来源</span></header>"),True),
                                    (shares.replace("<h3>流量来源分析</h3>","<header>同类作品流量来源</header>"),False),
                                    (shares.replace("25%","120%"),False),(shares.replace("25%","25% 展开更多"),False),
                                    (shares.replace("流量来源分析","同类作品流量来源分析"),False),
                                    (shares.replace("<section>",'<section data-work-id="other">'),False)):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert bool(probe.get("sourceBreakdown"))==bool(probe.get("sourceVisible"))==confirmed,probe
                assert "dou_plus" not in traffic_cards(probe["panel"],probe["cards"]),probe
            compact_paid='<section><h3>额外流量</h3><div><span>DOU+</span><b>2,409</b>次播放</div></section>'
            for block,expected in ((compact_paid,2409),(compact_paid.replace("次播放","%"),None),
                                   (compact_paid.replace("<b>2,409</b>次播放","播放量 2,409 次"),2409),
                                   (paid.replace("<section>",'<section data-work-id="other">'),None),
                                   (compact_paid.replace("次播放","元"),None),
                                   (compact_paid.replace("2,409","2 409"),None),
                                   (compact_paid.replace("<section>",'<section data-aweme-id="other">'),None),
                                   (compact_paid.replace("额外流量","同类作品额外流量"),None),
                                   (compact_paid+compact_paid,None)):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert traffic_cards(probe["panel"],probe["cards"]).get("dou_plus")==expected,probe
            # Flat source tables have their own headers. The quality block
            # and the source block are siblings of the verified work's tab bar.
            paidrow='<tr><td>DOU+投放</td><td>1,234</td><td>7%</td></tr>'
            table='<table><tr><th>来源</th><th>播放量</th><th>占比</th></tr>'+paidrow+'</table>'
            section='<section><h3>流量来源</h3>'+table+'</section>'
            aria=section
            for tag,role in (("table","table"),("tr","row"),("td","cell"),("th","columnheader")):
                aria=aria.replace("<"+tag+">",'<div role="'+role+'">').replace("</"+tag+">","</div>")
            for block,expected in (
                (aria,1234),
                (aria.replace('role="cell"','role="cell" aria-colspan="2"',1),None),
                (aria.replace('role="cell"','role="cell" hidden',1),None),
                (aria.replace("播放量","花费"),None),
                (section,1234),
                (section.replace("1,234","2,409 次"),2409),
                (section.replace("1,234","2,409 元"),None),
                (section.replace("1,234","2.4%"),None),
                ('<section aria-label="额外流量">'+table.replace('1,234','0')+'</section>',0),
                (table.replace('<table>','<table><caption>来源分布</caption>'),1234),
                (section.replace('流量来源','同类作品流量来源'),None),
                (section.replace('<section>','<section data-aweme-id="another">'),None),
                (section.replace('<h3>','<h3 hidden>'),None),
                (section.replace('<table>','<table hidden>'),None),
                (section.replace('<th>播放量</th>','').replace('<td>1,234</td>',''),None),
                (section.replace('播放量','花费'),None),
                (section.replace('<td>1,234</td>','<td hidden>1,234</td>'),None),
                (section.replace(paidrow,paidrow*2),None),
                (section+section,None),
                (table,None),
            ):
                await page.set_content(shell+tabs+metrics+block+'</div></div>')
                probe=await page.evaluate(_CARD_PROBE,dict(home=False,traffic=True,labels=panel_labels(False)))
                assert probe.get('flatTraffic') and '1,234' not in probe['panel'],probe
                sample=traffic_cards(probe['panel'],probe['cards'])
                assert sample.get('average_seconds')==10 and sample.get('dou_plus')==expected,probe
                if expected is not None:
                    assert all(probe.get(k) for k in ('sourceVisible','playColumn','paidRow','paidShare')),probe
            from mediahub.ks_creator_works import _RELEASE_ROWS
            target=dict(key="abc",title="完整测试标题#场景",plays="1234",pair="13/2",ids=["abc","456"])
            published=('<div><div>00:31</div><span>完整测试标题&nbsp;<span>#场景</span></span>'
                       '<div><span>已发布</span><time>2025-01-03 17:12</time></div>'
                       '<div><span>1,234</span><span>13</span><span>2</span></div></div>')
            for html,ok in ((published,True),(published.replace("1,234","0").replace("<div>",'<div data-photo-id="456">',1),True),
                            (published.replace("1,234","0"),False),(published.replace("已发布","待发布"),False),
                            (published.replace("1,234","999").replace(">13<",">1,234<"),False),
                            (published.replace("已发布","预约发布"),False),(published*2,False),
                            (published.replace("<div>",'<div data-photo-id="other">',1),False),
                            (published.replace("完整测试标题","非完整测试标题"),False)):
                await page.set_content(html)
                assert await page.evaluate(_RELEASE_ROWS,[target])==([["abc","2025-01-03 17:12"]] if ok else []),html
            # Reposted caption with one independently dated sibling. Neither
            # a stale counter nor the sibling's time can date the new work.
            other=published.replace("01-03","01-02").replace("1,234","876").replace(">13<",">31<")
            paired=dict(target,peer=dict(ids=["older"],minute="2025-01-02 17:12",plays="876",pair="2/31"))
            for html,ok in ((published+other,True),(other+published,True),(published,False),
                            (other,False),(published.replace("01-03","01-02")+other,False),
                            (published+other+other,False),(published+other.replace("876","875"),False),
                            (published.replace("已发布","预约发布")+other,False),
                            (published.replace("<div>",'<div data-photo-id="older">',1)+other,False),
                            (published.replace("<div>",'<div data-photo-id="abc">',1),True)):
                await page.set_content(html)
                assert await page.evaluate(_RELEASE_ROWS,[paired])==([["abc","2025-01-03 17:12"]] if ok else []),html
            from mediahub.ks_creator_comments import _ENTRY,_PICK,_VISIBLE_COMMENTS
            choice=dict(ids=["abc"],caption="完整测试标题#场景",when="2025-01-0317:12",mode="row")
            prompt='<button>选择视频</button>'
            card=('<div data-row-key="abc" style="cursor:pointer"><div>00:33</div><a href="https://example.invalid/">完整测试标题 #场景</a>'
                  '<span>2025-01-03 17:12:08</span><b>23</b></div>')
            for html,ok in ((card,True),(card*2,False),(card.replace("17:12","17:11"),False),
                            (card.replace("完整测试","其他测试"),False),(card.replace("pointer","auto"),False),
                            (card.replace("<span>",'<a href="/"><span>').replace("</span>","</span></a>"),False),
                            (card.replace('data-row-key="abc"','data-row-key="other"'),False),
                            (card.replace('data-row-key="abc"',''),False),
                            (card.replace("https://example.invalid/","https://cp.kuaishou.com/detail?photoId=other"),False)):
                await page.set_content(prompt+"<section><div>作品列表 共30个作品</div>"+html+"</section>")
                handle=await page.evaluate_handle(_PICK,choice)
                assert (handle.as_element() is not None)==ok,html
                if ok:
                    assert await handle.as_element().inner_text()=="2025-01-03 17:12:08"
                await handle.dispose()
            metrics=card.replace('data-row-key="abc"','').replace('<b>23</b>','<b>23</b><b>1</b><b>2</b>')
            await page.set_content(prompt+"<section><div>作品列表 共30个作品</div>"+metrics+"</section>")
            for counts,ok in ((["23","1","2"],True),(["24","1","2"],False),(["23","2","2"],False)):
                assert await page.evaluate("a=>!!("+_PICK+")(a)",dict(choice,counters=counts))==ok
            # A CP photo list can resolve the publication second for an otherwise
            # unkeyed chooser. Only the isolated, non-navigating timestamp is safe.
            split=card.replace('data-row-key="abc"','').replace("2025-01-03 17:12:08",
                            "<span>2025-01-03</span><span>17:12:08</span>")
            exact=dict(choice,when="2025-01-0317:12:08")
            for html,ok in ((split,True),(split*2,False),(split.replace("12:08","12:09"),False),
                            (split.replace("<span>17:",'<span tabindex="0">17:'),False),
                            (split.replace("<span>17:","<a href='/'>17:").replace(":08</span>",":08</a>"),False)):
                await page.set_content(prompt+"<section><div>作品列表 共30个作品</div>"+html+"</section>")
                assert await page.evaluate("a=>!!("+_PICK+")(a)",exact)==ok,html
            await page.set_content(prompt+"<section><div>作品列表 共30个作品</div>"+split+"</section>")
            assert not await page.evaluate("a=>!!("+_PICK+")(a)",choice)
            evidence=await page.evaluate(_PICK,dict(choice,mode="diagnose"))
            assert evidence==dict(dates=1,atTime=1,fullTitle=1,metrics=0,safe=0),evidence
            # The video chooser can omit all three counts. A unique ID +
            # complete caption in the CP response is independent evidence.
            keyed=dict(choice,listBound=True)
            bare=split.replace("<b>23</b>","")
            for html,ok in ((bare,True),(bare+bare.replace("17:12","17:13"),False),
                            (bare.replace("完整测试","其他测试"),False),(bare.replace("cursor:pointer","cursor:default"),False)):
                await page.set_content(prompt+"<section><div>作品列表 共30个作品</div>"+html+"</section>")
                assert bool(await page.evaluate(_PICK,dict(keyed,mode="stamp",when="")))==ok,html
                assert not await page.evaluate(_PICK,dict(choice,mode="stamp",when="")),html
            for html,ok in ((bare,True),(bare+bare,False),(bare.replace("17:12","17:13"),False),
                            (bare.replace("完整测试","其他测试"),False),
                            (bare.replace("cursor:pointer","cursor:default"),False),
                            (bare.replace("<div ",'<div data-row-key="other" ',1),False),
                            (bare+bare.replace("完整测试","其他测试"),False)):
                await page.set_content(prompt+"<section><div>作品列表 共30个作品</div>"+html+"</section>")
                assert await page.evaluate("a=>!!("+_PICK+")(a)",keyed)==ok,html
                assert not await page.evaluate("a=>!!("+_PICK+")(a)",choice),html
            await page.set_content(prompt+card)
            assert await page.evaluate("a=>!!("+_PICK+")(a)",dict(choice,mode="active"))
            assert not await page.evaluate("a=>!!("+_PICK+")(a)",dict(choice,mode="active",when="2025-01-0317:12:01"))
            panel='<section><h2>作品列表 共30个作品</h2><div id="videos" style="overflow-y:auto;height:100px">'
            older=''.join(f'<div style="height:60px"><span>2025-01-{d:02} 17:12:08</span></div>' for d in range(4,14))
            chooser=panel+older+'</div></section>'
            await page.set_content(prompt+chooser)
            assert await page.evaluate(_PICK,dict(choice,mode="advance"))=="moved"
            assert await page.locator("#videos").evaluate("n=>n.scrollTop>0")
            assert await page.evaluate(_PICK,dict(choice,mode="advance"))=="end"
            assert await page.evaluate("()=>window.scrollY===0")
            for html in (chooser+chooser,chooser.replace("作品列表","评论列表"),chooser.replace("01-04","01-03"),
                         chooser.replace("overflow-y:auto","overflow-y:visible")):
                await page.set_content(prompt+html)
                assert await page.evaluate(_PICK,dict(choice,mode="advance"))!="moved"
                assert await page.locator("#videos").first.evaluate("n=>n.scrollTop===0")
            selected=prompt+card
            from mediahub.ks_creator_comments import _REPLY_DISCLOSURE
            disclosure=('<li data-comment-id="rootA"><span>已核实根正文</span>'
                        '<button type="button" aria-expanded="false" aria-controls="kr1">展开1条回复</button>'
                        '<div id="kr1" hidden></div></li>')
            for markup,ok in ((disclosure,True),(disclosure.replace("data-comment-id","data-comment-id-str"),True),
                              (disclosure.replace("data-comment-id","data-comment_id"),True),
                              (disclosure.replace("data-comment-id","data-cid").replace("展开1条回复","共1条回复"),True),
                              (disclosure.replace("展开1条回复","查看回复（1）"),True),
                              (disclosure.replace("<li ",'<li data-cid="other" '),False),
                              (disclosure.replace("<li ",'<li data-comment-id-str="other" '),False),
                              (disclosure*2,False),(disclosure.replace('rootA','other'),False),
                              (disclosure.replace('>展开1条回复<',' aria-label="展开1条回复"><'),True),
                              (disclosure.replace('>展开1条回复<',' aria-label="展开1条回复">回复<'),False),
                              (disclosure.replace('>展开1条回复<',' aria-label="回复">展开1条回复<'),False),
                              (disclosure.replace('>展开1条回复<',' aria-label="展开1条回复" aria-labelledby="other"><'),False),
                              (disclosure.replace("展开1条回复","展开 <span>1 条</span> 回复"),True),
                              (disclosure.replace("展开1条回复","回复"),False),
                              (disclosure.replace("<li ","<li data-photo-id='other' "),False),
                              (disclosure.replace("<button ","<button data-action='delete' "),False),
                              (disclosure+'<div id="kr1" hidden></div>',False),
                              ('<form>'+disclosure+'</form>',False)):
                await page.set_content(selected+markup)
                assert await page.evaluate("a=>!!("+_REPLY_DISCLOSURE+")(a)",
                                           dict(params=choice,roots=["rootA"],numbers=[]))==ok,markup
            for markup,kind in ((disclosure+disclosure.replace("kr1","kr2"),'multiple'),
                                (disclosure*2,'unverified'),(disclosure.replace("rootA","other"),'unverified'),
                                ('<div data-comment-id="rootA"><span>展开1条回复</span></div>','row_label'),
                                ('<span>查看回复</span>','loose_label'),('<button>回复</button>','absent')):
                await page.set_content(selected+markup)
                args=dict(params=choice,roots=["rootA"],numbers=[])
                assert await page.evaluate(_REPLY_DISCLOSURE,dict(args,measure=True))==kind
                assert await page.evaluate(_REPLY_DISCLOSURE,args) is None
            proof=dict(params=choice,items=[
                dict(id="r1",body="第一条内容",name="作者甲",minute="2025-01-04 08:10"),
                dict(id="r2",body="第二条内容",name="作者乙",minute="2025-01-04 08:11")])
            rows=('<div><div><a href="/user">作者甲</a><p>第一条内容</p></div>'
                  '<div><span>作者乙</span><p>第二条内容</p></div></div>')
            compact='<li><span>作者甲</span>第一条内容<time>2025-01-04 08:10</time></li>'
            for part,ok in ((compact,True),(compact.replace("作者甲","作者乙"),False),
                            (compact.replace("08:10","08:11"),False),(compact.replace("第一条内容","第一条"),False),
                            (compact.replace("<li>",'<li data-cid="another">'),False)):
                await page.set_content(selected+part+'<div><span>作者乙</span><p>第二条内容</p></div>')
                check=await page.evaluate(_VISIBLE_COMMENTS,dict(proof,measure=True))
                assert (check["matched"]==2 and not check["issue"])==ok,(part,check)
            # A truncated body needs an exact accessible label and its own
            # metadata. Do not confuse a common prefix with a full comment.
            for markup,ok in (('<p title="第一条内容">第一条内…</p>',True),
                              ('<p aria-label="第一条内容">第一条内...</p>',True),
                              ('<p title="第一条内容">其他内容…</p>',False),
                              ('<p title="第一条内容" aria-label="另一条">第一条内…</p>',False),
                              ('<p>第一条内…</p>',False),('<p title="第一条内容">第一…</p>',False)):
                await page.set_content(selected+rows.replace("<p>第一条内容</p>",markup))
                check=await page.evaluate(_VISIBLE_COMMENTS,dict(proof,measure=True))
                assert (check["matched"]==2 and not check["issue"])==ok,(markup,check)
            # Exercise the entire disclosure and visible-panel proof on a
            # local fixture. A reparented panel cannot attest the reply.
            await page.set_content(selected+disclosure)
            await page.evaluate("""rows=>document.querySelector('[aria-controls=kr1]').addEventListener('click',e=>{
                const panel=document.getElementById('kr1');
                e.currentTarget.setAttribute('aria-expanded','true');
                panel.innerHTML=rows; panel.hidden=false;
            })""",rows)
            handle=await page.evaluate_handle(_REPLY_DISCLOSURE,dict(params=choice,roots=["rootA"],numbers=[]))
            panelProof=dict(proof,measure=True,replyPanel=dict(root="rootA",id="kr1"))
            assert await page.evaluate(_VISIBLE_COMMENTS,panelProof)==-1
            await handle.as_element().click(timeout=1500)
            detail=await page.evaluate(_VISIBLE_COMMENTS,panelProof)
            assert detail["matched"]==2 and not detail["issue"],detail
            await page.locator("#kr1").evaluate("p=>p.parentElement.setAttribute('data-commentid','other')")
            assert await page.evaluate(_VISIBLE_COMMENTS,panelProof)==-1
            expanded='<li data-comment-id="rootA"><div id="kr1">'+rows+'</div></li>'
            # If the reply request omitted the work number, the pinned panel
            # must corroborate every exact child ID, including duplicate bodies.
            strict=dict(panelProof,items=[dict(item,body="相同回复",requireId=True) for item in proof["items"]])
            replies='<div data-comment-id="r1"><span>作者甲</span><p>相同回复</p></div><div data-comment-id="r2"><span>作者乙</span><p>相同回复</p></div>'
            for body,ok in ((replies,True),(replies.replace("data-comment-id","data-comment-id-str"),True),
                            (replies.replace("data-comment-id","data-comment_id"),True),
                            (replies.replace('data-comment-id="r1"','data-comment_id="r1" data-comment-id-str="other"'),False),
                            (replies.replace('data-comment-id="r1"',''),False),
                            (replies.replace("r1","r2"),False),(replies.replace("相同回复","另一条",1),False),
                            (replies.replace("r2","missing"),False)):
                await page.set_content(selected+expanded.replace(rows,body))
                detail=await page.evaluate(_VISIBLE_COMMENTS,strict)
                assert (detail["matched"]==2 and not detail["issue"])==ok,(body,detail)
            for html,ok in ((expanded,True),(expanded.replace("rootA","rootB"),False),
                            (expanded.replace('id="kr1"','id="kr1" hidden'),False),
                            (expanded.replace(rows,"")+rows,False)):
                await page.set_content(selected+html)
                result=await page.evaluate(_VISIBLE_COMMENTS,dict(proof,replyPanel=dict(root="rootA",id="kr1")))
                assert (result==2)==ok,(html,result)
            for html,ok in ((selected+rows,True),
                            (selected+rows.replace("作者甲","其他人"),False),
                            (selected+rows.replace("作者甲","<time>2025/01/04 08:10:42</time>").replace("<a href=\"/user\">","<div>").replace("</a>","</div>"),True),
                            (selected+rows.replace("第一条内容","第二条内容"),False),
                            (selected+rows.replace("<p>","<p hidden>",1),False),
                            (selected+rows.replace("作者乙","作者甲"),False),
                            (selected+rows.replace("<p>",'<p data-comment-id="wrong">',1),False),
                            (selected+rows.replace("<p>",'<p data-photo-id="wrong">',1),False),
                            (selected+rows+rows,False),
                            (selected.replace("17:12","17:13")+rows,False),
                            (selected.replace('key="abc"','key="other"')+rows,False),
                            (selected+rows+'<section>作品列表 共30个作品</section>',False)):
                await page.set_content(html)
                assert (await page.evaluate(_VISIBLE_COMMENTS,proof)==2)==ok,html
            for suffix,ok in (('<button>回复</button>',True),('<span role="button">展开全文</span>',True),
                              ('回复',False),('<button>未知</button>',False),('<span>额外正文</span><button>回复</button>',False)):
                await page.set_content(selected+rows.replace("第一条内容","第一条内容"+suffix))
                detail=await page.evaluate(_VISIBLE_COMMENTS,dict(proof,measure=True))
                assert (detail["matched"]==2)==ok and detail["inlineActions"]==int(ok),(detail,suffix)
            # A larger work-level counter must not supply a missing row.
            # Emit a count only for a verified body on this selected card.
            partial=dict(proof,measure=True)
            for contents,confirmed,issue in ((rows,2,""),(rows.replace("第二条内容","其他评论"),1,"body"),
                                             (rows.replace("作者乙","未知"),1,"metadata")):
                await page.set_content(selected+contents+'<footer>共 3 条评论</footer>')
                feedback=await page.evaluate(_VISIBLE_COMMENTS,partial)
                assert (feedback["matched"],feedback["issue"])==(confirmed,issue),feedback
            missing=dict(partial,items=[dict(id="r0",body="未显示的内容",name="作者丙",minute="2025-01-04 08:09"),
                                        *proof["items"]])
            await page.set_content(selected+rows)
            result=await page.evaluate(_VISIBLE_COMMENTS,missing)
            assert (result["matched"],result["positions"],result["issue"])==(2,[1,2],"body"),result
            assert result["corroborated"]==[1,2]
            keyed=('<li data-comment-id="r1"><span>第一条内容</span><span>作者甲</span></li>'
                   '<li data-comment-id="r2"><span>第二条内容</span><time>2025-01-04 08:11</time></li>')
            await page.set_content(selected+keyed)
            result=await page.evaluate(_VISIBLE_COMMENTS,missing)
            assert result["positions"]==result["corroborated"]==[1,2],result
            await page.set_content(selected+keyed.replace("<span>作者甲","</li><li><span>作者甲"))
            result=await page.evaluate(_VISIBLE_COMMENTS,missing)
            assert 1 not in result["corroborated"],result
            await page.set_content(selected+rows)
            # Reconciliation uses indexes within one captured page, even
            # when the missing root moves between the two rendered anchors.
            for index,anchors in ((1,[0,2]),(2,[0,1])):
                entries=list(proof["items"])
                entries.insert(index,missing["items"][0])
                sample=await page.evaluate(_VISIBLE_COMMENTS,dict(partial,items=entries))
                assert sample["issue"]=="body" and sample["matched"]==2,sample
                assert sample["positions"]==sample["corroborated"]==anchors and not sample["missingWithId"],sample
            await page.set_content(selected+rows.replace('<p>第一条','<p data-comment-id="r1">第一条').replace("作者甲","其他人"))
            id_only=await page.evaluate(_VISIBLE_COMMENTS,missing)
            assert id_only["positions"]==[1,2] and id_only["corroborated"]==[2],id_only
            twin=dict(proof,measure=True,items=[dict(row,body="同一条内容") for row in proof["items"]])
            both=rows.replace("第一条内容","同一条内容").replace("第二条内容","同一条内容")
            # Equal text in two separate rows is common. A timestamp shared
            # by both cannot settle identity without another discriminator.
            for html,ok in ((both,True),(both.replace("作者乙","作者甲"),False),
                            (both.replace("作者甲","其他人"),False),(both+both,False),
                            (both.replace('href="/user"','href="/user" hidden'),False),
                            (both.replace('<div><a','<div data-comment-id="wrong"><a'),False),
                            (both.replace("</div><div>",""),False)):
                await page.set_content(selected+html)
                row_proof=await page.evaluate(_VISIBLE_COMMENTS,twin)
                assert row_proof["repeated"]==1 and (row_proof["matched"]==2)==ok,(row_proof,html)
            twins=dict(twin,items=[dict(row,name="同名",minute="2025-01-04 08:10") for row in twin["items"]])
            identical=both.replace("作者甲","同名").replace("作者乙","同名")
            pinned=identical.replace('<div><a','<div data-comment-id="r1"><a').replace('<div><span','<div data-comment-id="r2"><span')
            for html,ok in ((identical,False),(pinned,True),(pinned.replace('="r2"','="r1"'),False)):
                await page.set_content(selected+html)
                assert ((await page.evaluate(_VISIBLE_COMMENTS,twins))["matched"]==2)==ok,html
            glyph='<img class="emoji" alt="[赞]" width="16" height="16">'
            rich=dict(proof,measure=True,items=[dict(proof["items"][0],body="好[赞]"),proof["items"][1]])
            wrapped='<span class="emoji"><img alt="[赞]" width="16" height="16"></span>'
            for icon,ok in ((glyph,True),(wrapped,True),(wrapped.replace('class="emoji"','hidden class="emoji"'),False),
                            (wrapped.replace("emoji","avatar"),False),(wrapped.replace("<img ",'<img title="[微笑]" '),False),(glyph.replace("emoji","avatar"),False),
                            (glyph.replace("[赞]","[微笑]"),False),(glyph.replace("<img ","<img hidden "),False)):
                await page.set_content(selected+rows.replace("第一条内容","好"+icon))
                row_proof=await page.evaluate(_VISIBLE_COMMENTS,rich)
                assert (row_proof["matched"]==2)==ok and "作者甲" not in str(row_proof),(row_proof,icon)
            control='<div data-photo-id="123"><button>查看评论</button></div>'
            sibling=('<table><tr><td><a href="https://cp.kuaishou.com/#/detail?photoIdStr=abc">详情</a></td>'
                     '<td><a href="#">查看评论</a></td></tr></table>')
            for html,expected in ((control,True),(control+control,False),
                                  (sibling,True),(sibling.replace("=abc","=other"),False),
                                  (sibling.replace("<tr>",'<tr data-photo-id="wrong">'),False),
                                  (sibling.replace('href="#"','href="javascript:void(0)"'),False),
                                  (sibling.replace("查看评论","删除评论"),False),
                                  ('<tr></tr><div data-photo-id="123"><a href="#">查看评论</a></div>',True),
                                  ('<div data-photo-id="123"><span class="comment-count" style="cursor:pointer">2</span></div>',True),
                                  ('<aside><span style="cursor:pointer">评论管理</span></aside>',True),
                                  ('<div class="sideBar"><div style="cursor:pointer">评论管理</div></div>',True),
                                  ('<div class="side-menu"><li style="cursor:pointer">收到的评论</li></div>',True),
                                  ('<div class="side-menu"><li>收到的评论</li></div>',False),
                                  ('<div class="sideBar"><div style="cursor:pointer">删除评论</div></div>',False),
                                  ('<article data-work-id="123"><span style="cursor:pointer">2条评论</span></article>',True),
                                  ('<article data-work-id="123"><button><i class="icon-comment"></i>2</button></article>',True),
                                  ('<article data-work-id="123"><button><i class="icon-like"></i>2</button></article>',False),
                                  ('<article data-work-id="123"><button data-action="send"><i class="icon-comment"></i>2</button></article>',False),
                                  ('<article data-work-id="123"><button aria-pressed="false">评论</button></article>',False),
                                  ('<article data-work-id="123"><button><i class="like-comment"></i>2</button></article>',False),
                                  ('<article data-work-id="123"><button title="回复评论">评论</button></article>',False),
                                  ('<article data-work-id="123"><div class="reply" style="cursor:pointer"><span>评论</span></div></article>',False),
                                  ('<article data-work-id="123"><span class="caption" style="cursor:pointer">评论</span></article>',False),
                                  (control.replace('123','456'),False),
                                  ('<a href="https://www.kuaishou.com/comment?photoId=123">评论管理</a>',False),
                                  ('<a href="https://cp.kuaishou.com/article/comment">评论管理</a>',True)):
                await page.set_content(html)
                handle=await page.evaluate_handle(_ENTRY,["123","abc"])
                assert (handle.as_element() is not None)==expected
                await handle.dispose()
            lazy='<article data-work-id="123" style="margin:100px;width:150px;height:70px">目标<button>查看评论</button></article>'
            await page.set_content('<style>article:not(:hover) button{display:none}</style>'+lazy)
            await page.mouse.move(0,0)
            count=await page.evaluate(_ENTRY,dict(ids=["123"],measure=True))
            assert count["hover"]==1 and count["work"]==0,count
            handle=await page.evaluate_handle(_ENTRY,dict(ids=["123"],mode="hover"))
            await handle.as_element().hover(timeout=1500)
            await handle.dispose()
            assert (await page.evaluate(_ENTRY,dict(ids=["123"],measure=True)))["work"]==1
            await page.locator("article").evaluate("row=>row.dataset.workId='other'")
            assert (await page.evaluate(_ENTRY,dict(ids=["123"],measure=True)))["work"]==0
            await page.set_content(lazy.replace('<button>查看评论</button>','')*2)
            handle=await page.evaluate_handle(_ENTRY,dict(ids=["123"],mode="hover"))
            assert handle.as_element() is None
            await handle.dispose()
            pair=dict(ids=["abc"],cover="https://example.invalid/cover?v=1",title="完整标题 #测试",measure=True)
            row=('<li style="width:200px;height:80px"><div class="cover" '
                 'style="background-image:url(https://example.invalid/cover?v=1)"></div>'
                 '<div>完整标题 <span>#测试</span></div><button>查看评论</button></li>')
            await page.set_content('<style>li:not(:hover) button{display:none}</style><ul>'+row+'</ul>')
            await page.mouse.move(600,500)
            got=await page.evaluate(_ENTRY,pair)
            assert (got["rows"],got["hover"],got["covered"],got["titled"],got["paired"])==(1,1,1,1,1),got
            await page.locator("li").hover()
            assert (await page.evaluate(_ENTRY,pair))["work"]==1
            for html in (row.replace("?v=1","?v=2"),row.replace("完整标题","同名标题"),
                         row.replace("<li ",'<li data-photo-id="other" '),row.replace("<button>","<button data-action='delete'>")):
                await page.set_content('<ul>'+html+'</ul>')
                assert not (await page.evaluate(_ENTRY,pair))["work"]
            for html,count in (('<div class="leftMenu"><span role="menuitem">评论</span></div>',1),
                               ('<span role="menuitem">评论</span>',0),
                               ('<aside><span role="menuitem" data-action="send">评论</span></aside>',0)):
                await page.set_content(html)
                assert (await page.evaluate(_ENTRY,pair))["menu"]==count
            await page.set_content('<article><img src="https://example.invalid/cover"><p>作品标题</p><button>评论</button></article>')
            for title,expected in (("作品标题",True),("不同标题",False)):
                handle=await page.evaluate_handle(_ENTRY,dict(ids=["abc"],cover="https://example.invalid/cover",title=title))
                assert (handle.as_element() is not None)==expected
                await handle.dispose()
        finally:
            await browser.close()


if __name__=="__main__":
    import asyncio
    asyncio.run(creator_report_smoke())
    main()
