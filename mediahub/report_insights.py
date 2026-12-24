"""Read a bounded selection of creator analytics through the guarded local bridge."""
from contextlib import closing
import json
import logging
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from . import catalog
from .local_report import period, published, scope
from .report_analytics import home, detail

ORIGIN="https://creator.douyin.com"
HOME="/creator-micro/home"
_LOCK=threading.Lock()


def matches(text,number):
    values=re.findall(r"(?m)^\s*抖音号\s*[:：]?\s*([A-Za-z0-9_.-]+)\s*$",text)
    return bool(number and values and set(values)=={number})


async def read_creator(account_id,body,runtime,get_session,model,leases,kind):
    if not isinstance(body,dict) or not runtime.browser or not runtime.engine:
        return {}
    first,last=body.get("start",""),body.get("last","")
    if any(not isinstance(v,str) or not re.fullmatch(r"\d{4}-\d\d-\d\d",v) for v in (first,last)):
        return {}
    items=body.get("items")
    if not isinstance(items,list) or len(items)>3 or any(not isinstance(v,str) or not re.fullmatch("[0-9]{12,24}",v) for v in items):
        return {}
    with get_session() as db:
        account=db.get(model,account_id)
        if not account or account.platform!="douyin" or account.status!="active" or not account.storage_state:
            return {}
        number=str(account.douyin_id or "").strip()
        if not number:
            return {}
        revision=account.login_revision
        if body.get("revision")!=revision:
            return {}
        identity=runtime.browser.identity_for(account)

    def allowed():
        return not leases._lease_is_alive(runtime.open_browsers.get(account_id))

    from .xhs_auto_notifications import pacing_delay
    decision=runtime.engine.risk.preflight(account_id,kind)
    if not decision.allowed:
        delay=pacing_delay(decision)
        return {"state":"pacing","after":delay} if delay else {"state":"guarded"}
    async def collect():
        if not allowed():
            return {},"risk_deferred:manual"
        page=await runtime.browser.new_page(identity,True)
        try:
            async def visible(path):
                if not allowed():
                    return ""
                response=await page.goto(ORIGIN+path,wait_until="domcontentloaded",timeout=9000)
                if not response or response.status!=200:
                    return ""
                app=page.locator('div[id^="garfish_app_for_creator_mono_pc"]:visible').first
                # Profile and counters hydrate independently. Re-read the same
                # page only, never reload it or repeat a blocked navigation.
                text=""
                for delay in (950,1000,1500,2000):
                    await page.wait_for_timeout(delay)
                    if not allowed():
                        return ""
                    shell=await page.locator("body").inner_text(timeout=2000)
                    if re.search("请先登录|安全验证|访问过于频繁|请完成验证|验证码登录",shell):
                        return ""
                    if "抖音号" in shell and not matches(shell,number):
                        text=""
                        continue
                    text=await app.inner_text(timeout=2000) if await app.count() else ""
                    if path==HOME:
                        if not matches(shell,number):
                            text=""
                            continue
                        if "抖音号" in text and not matches(text,number):
                            return ""
                        if home(text,first,last):
                            break
                    elif detail(text):
                        break
                current=urlsplit(page.url)
                if (current.scheme!="https" or current.netloc!="creator.douyin.com" or
                    current.path.rstrip("/")!=path.split("?",1)[0] or not allowed() or
                    re.search("请先登录|安全验证|访问过于频繁|请完成验证|验证码登录",text)):
                    return ""
                return text[:60000]
            overview=await visible(HOME)
            if not overview:
                return {},"risk_deferred:unverified"
            values={"home":home(overview,first,last),"details":{}}
            for item in items:
                try:
                    path="/creator-micro/work-management/work-detail/"+item
                    text=await visible(path+"?enter_from=content")
                    if not text or ("抖音号" in text and not matches(text,number)):
                        break
                    data=detail(text)
                    if not data:
                        continue
                    values["details"][item]=data
                    tab=page.get_by_text("流量分析",exact=True)
                    if allowed() and await tab.count()==1 and await tab.is_visible():
                        # No link navigation, form submission or promotion actions.
                        if await tab.evaluate("e=>!!e.closest('[role=tab],.semi-tabs-tab')&&!e.closest('a,form')"):
                            await tab.click(timeout=1800)
                            await page.wait_for_timeout(950)
                            traffic=await page.locator('div[id^="garfish_app_for_creator_mono_pc"]:visible').first.inner_text(timeout=2000)
                            if (page.url.split("?")[0]!=ORIGIN+path or not allowed() or
                                    ("抖音号" in traffic and not matches(traffic,number)) or
                                    re.search("安全验证|请先登录|访问过于频繁",traffic)):
                                break
                            if not re.search("加载失败|页面出错|请求失败",traffic):
                                fields=detail(traffic)
                                for field in ("dou_plus","average_seconds","completion_pct","bounce_pct"):
                                    if field in fields:
                                        data.setdefault(field,fields[field])
                except Exception as exc:
                    # Retain verified observations; never continue navigating after failure.
                    logging.getLogger(__name__).info("creator detail stopped account=%s error=%s",account_id,type(exc).__name__)
                    values["state"]="interrupted"
                    break
            with get_session() as db:
                current=db.get(model,account_id)
                if not current or current.login_revision!=revision or current.douyin_id!=number or not allowed():
                    return {},"risk_deferred:changed"
            return values,""
        finally:
            await runtime.browser.finish_page(identity,page)
    data,err=await runtime.engine.guarded_read_pair(account_id,kind,"creator-report:"+str(account_id),collect,empty_result={})
    if err:
        state={"risk_deferred:manual":"manual","risk_deferred:unverified":"identity",
               "risk_deferred:changed":"changed"}.get(err,"guarded" if str(err).startswith("risk_deferred:") else "unavailable")
        return {"state":state}
    return data


def _key(wb,key,start,last):
    try:
        records=catalog.rows(wb.source,"SELECT login_revision FROM douyinaccount WHERE platform='douyin' AND id=?",(key[1],))
    except sqlite3.Error:
        return None
    if len(records)!=1 or type(records[0]["login_revision"]) is not int:
        return None
    return (key[1]+"/"+str(records[0]["login_revision"]),start.date().isoformat(),last.date().isoformat())


def cached(wb,key,start,last):
    if key[0]!="douyin" or not hasattr(wb,"history"):
        return {},{}
    try:
        args=_key(wb,key,start,last)
        if not args:
            return {},{}
        with closing(wb.history.connect()) as db:
            row=db.execute("SELECT payload FROM creator_reports WHERE account=? AND first=? AND last=?",
                           args).fetchone()
        data=json.loads(row[0]) if row else {}
        return data.get("home",{}),data.get("details",{})
    except (sqlite3.OperationalError,ValueError):
        return {},{}


STATES={"interrupted":"作品页读取中断，保留已核实数据","reading":"正在读取创作者中心","waiting":"等待平台操作间隔后自动重试","pacing":"仍在平台操作间隔内",
        "guarded":"平台暂缓读取","manual":"账号页面正在使用","identity":"未核实创作者页面或账号",
        "changed":"登录状态已变化","unavailable":"未取得有效响应","period":"未核实所选周期的首页数据",
        "verified":"已核实首页数据"}


def collection_note(wb,key,start,last):
    if key[0]!="douyin" or not hasattr(wb,"history"):
        return ""
    args=_key(wb,key,start,last)
    if not args:
        return ""
    try:
        with closing(wb.history.connect()) as db:
            row=db.execute("SELECT payload,checked FROM creator_reports WHERE account=? AND first=? AND last=?",args).fetchone()
        if not row:
            return ""
        payload=json.loads(row[0])
        status=payload.get("state","unavailable")
        if status in ("reading","waiting") and time.time()-row[1]>300:
            status="unavailable"
        return "创作者中心补采 · "+STATES.get(status,STATES["unavailable"])+f" · 已核实作品明细 {len(payload.get('details',{}))} 条"
    except (sqlite3.Error,ValueError):
        return ""


def request_insights(wb,report):
    token=getattr(wb,"xhs_auto_token",None)
    if not token:
        return
    start,end,last,_=period(report)
    if (last-start).days>31:
        return
    accounts={k:v for k,v in scope(report).items() if k[0]=="douyin" and re.fullmatch("[1-9][0-9]{0,15}",k[1])}
    if not accounts:
        return
    rows=published(wb.source,start,end,accounts)
    def worker():
        if not _LOCK.acquire(False):
            return
        try:
            with closing(wb.history.connect()) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS creator_reports(account TEXT,first TEXT,last TEXT,
                           checked INTEGER,payload TEXT,PRIMARY KEY(account,first,last))""")
                retry={}
                queue=list(accounts)
                for key in queue:
                    args=_key(wb,key,start,last)
                    if not args:
                        continue
                    if wb.stop_event.is_set():
                        return
                    found=db.execute("SELECT checked,payload FROM creator_reports WHERE account=? AND first=? AND last=?",args).fetchone()
                    now=int(time.time())
                    previous=json.loads(found[1]) if found else {}
                    if key in retry:
                        if wb.stop_event.wait(max(0,retry[key]-time.monotonic())):
                            return
                    elif found and now-found[0] < (300 if not previous or previous.get("state") in ("reading","waiting","unavailable") else 1800):
                        continue
                    items=[str(w["item_id"]) for w in rows if w["key"]==key and re.fullmatch("[0-9]{12,24}",str(w["item_id"]))]
                    known=previous.get("details",{})
                    items.sort(key=lambda item:item in known)
                    with db:
                        db.execute("INSERT OR REPLACE INTO creator_reports VALUES (?,?,?,?,?)",
                                   (*args,int(time.time()),json.dumps({**previous,"state":"reading"})))
                    try:
                        result=catalog.call(wb.upstream_port,"/api/mediahub/report-read?account_id="+key[1],
                                    {"start":args[1],"last":args[2],"items":items[:3],"revision":int(args[0].split("/")[1])},timeout=75,xhs_auto_token=token)
                    except (OSError,ValueError):
                        result={}
                    if not isinstance(result,dict):
                        result={}
                    state=result.get("state")
                    delay=result.get("after")
                    if state=="pacing" and type(delay) is int and 0<delay<=90 and key not in retry:
                        retry[key]=time.monotonic()+delay
                        queue.append(key)
                        state="waiting"
                    if state not in STATES:
                        state=("verified" if result.get("home") else "period" if "home" in result else "unavailable")
                    incoming=result.get("details",{})
                    for ident,fields in incoming.items():
                        if ident in items[:3] and fields:
                            known[ident]={**known.get(ident,{}),**fields}
                    payload={"home":result.get("home") or previous.get("home",{}),"details":known,"state":state}
                    getattr(wb,"logger",logging.getLogger(__name__)).info(
                        "creator report account=%s state=%s home_fields=%d work_details=%d requested=%d",
                        key[1],state,len(result.get("home",{})),len(incoming),len(items[:3]))
                    with db:
                        db.execute("UPDATE creator_reports SET payload=? WHERE account=? AND first=? AND last=?",
                                   (json.dumps(payload),*args))
        finally:
            _LOCK.release()
    thread=threading.Thread(target=worker,name="creator-report",daemon=True)
    thread.start()
    return thread
