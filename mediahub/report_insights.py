"""Read a bounded selection of creator analytics through the guarded local bridge."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from . import catalog
from .local_report import ZONE, period, published, scope
from .report_analytics import home, detail

ORIGIN="https://creator.douyin.com"
HOME="/creator-micro/home"
_LOCK=threading.Lock()


def matches(text,number):
    # A line break or a copy button may separate the label and full handle.
    # Never accept a prefix, display name, or a partially masked second label.
    text=text.replace("\u200b","").replace("\ufeff","")
    labels=re.findall(r"(?m)^[ \t\u00a0]*抖音号",text)
    values=re.findall(r"(?m)^[ \t\u00a0]*抖音号\s*[:：]?\s*([A-Za-z0-9_.-]+)"
                      r"(?:[ \t\u00a0]*[|｜]?[ \t\u00a0]*复制(?:号码)?)?[ \t\u00a0]*$",text)
    return bool(number and values and len(values)==len(labels) and set(values)=={number})


def _ids(account):
    return tuple(str(getattr(account,key,"") or "").strip() for key in ("douyin_id","uid","sec_uid"))


def _self_match(user,expected):
    number,uid,sec_uid=expected
    handle=str(user.get("unique_id") or user.get("short_id") or "").strip()
    if handle and handle!="0" and number and handle!=number:
        return False
    comparable=[]
    for name,value in (("uid",uid),("sec_uid",sec_uid)):
        actual=str(user.get(name) or "").strip()
        if value not in ("","0") and actual not in ("","0"):
            comparable.append(actual==value)
    return all(comparable) if comparable else None


def _self_response(response,page):
    # Only a self response made by this creator page may stand in for a
    # missing handle. A public profile, a main-site session or an iframe cannot.
    url=urlsplit(response.url)
    return (url.scheme=="https" and url.netloc=="creator.douyin.com"
            and url.path.rstrip("/")=="/aweme/v1/web/user/profile/self"
            and response.request.frame==page.main_frame)


def _page_state(url,path,shell,status=200):
    current=urlsplit(url)
    if status in (403,429,461,471):
        return "limited"
    if re.search(r"安全验证|请完成验证|人机验证|滑块验证",shell) or re.search("/(?:captcha|verifycenter)(?:/|$)",current.path):
        return "verification"
    if re.search("访问过于频繁|访问频繁|操作频繁",shell):
        return "limited"
    if status==401 or re.search("请先登录|验证码登录|扫码登录|登录后使用",shell) or re.search("/login(?:/|$)",current.path):
        return "login"
    if current.scheme!="https" or current.netloc!="creator.douyin.com" or current.path.rstrip("/")!=path.split("?",1)[0]:
        return "redirect"
    return "" if status==200 else "unavailable"


def _preset(first,last,today):
    monday=today-timedelta(days=today.weekday())
    if (first,last)==((monday-timedelta(days=7)).isoformat(),(monday-timedelta(days=1)).isoformat()):
        return "上周"
    if first==last==(today-timedelta(days=1)).isoformat():
        return "昨日"
    return ""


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
        if not account or account.platform!="douyin" or account.status!="active":
            return {}
        if not (account.storage_state or getattr(account,"creator_storage_state","")):
            return {"state":"login"}
        expected=_ids(account)
        number=expected[0]
        if not any(v not in ("","0") for v in expected):
            return {"state":"account_missing"}
        revision=account.login_revision
        if body.get("revision")!=revision:
            return {}
        identity=runtime.browser.identity_for(account)

    def unchanged(current):
        return (current and current.platform=="douyin" and current.status=="active"
                and current.login_revision==revision and _ids(current)==expected)

    def allowed():
        return not leases._lease_is_alive(runtime.open_browsers.get(account_id))

    from .xhs_auto_notifications import pacing_delay
    decision=runtime.engine.risk.preflight(account_id,kind)
    if not decision.allowed:
        until=getattr(decision,"next_allowed_at",None)
        if getattr(decision,"signal",None) in ("cooldown","probe_gap") and isinstance(until,datetime):
            if until.tzinfo is None:
                until=until.replace(tzinfo=timezone.utc)
            due=int(until.timestamp())+1
            if time.time()<due<time.time()+86400:
                return {"state":"guarded","retry_at":due}
        delay=pacing_delay(decision)
        return {"state":"pacing","after":delay} if delay else {"state":"guarded"}
    async def collect():
        if not allowed():
            return {},"risk_deferred:manual"
        with get_session() as db:
            if not unchanged(db.get(model,account_id)):
                return {},"risk_deferred:changed"
        page=await runtime.browser.new_page(identity,False)
        profiles=[]
        profile_count=0
        verified_self=False
        def observe(response):
            nonlocal profile_count
            try:
                if _self_response(response,page):
                    profile_count+=1
                    if profile_count<=4:
                        profiles.append(response)
            except Exception:
                # A detached worker/frame provides no evidence of ownership.
                return

        async def check_profile():
            nonlocal verified_self
            if profile_count>4:
                return "interrupted"
            while profiles:
                response=profiles.pop(0)
                if response.status in (403,429,461,471):
                    return "limited"
                if response.status==401:
                    return "login"
                if response.status!=200:
                    continue
                try:
                    from app.platforms.douyin.auth import parse_self_profile_response
                    raw=await asyncio.wait_for(response.body(),timeout=2)
                    if len(raw)>1_000_000:
                        continue
                    user,error=parse_self_profile_response(json.loads(raw))
                except Exception:
                    continue
                if error=="logged_out":
                    return "login"
                if user:
                    matched=_self_match(user,expected)
                    if matched is False:
                        return "identity"
                    if matched:
                        verified_self=True
            return ""

        async def panel(path):
            if not allowed():
                return "","manual"
            shell=await page.locator("body").inner_text(timeout=2000)
            state=_page_state(page.url,path,shell) or await check_profile()
            if state:
                return "",state
            if "抖音号" in shell and not matches(shell,number):
                return "","identity"
            app=page.locator('div[id^="garfish_app_for_creator_mono_pc"]:visible').first
            text=await app.inner_text(timeout=2000) if await app.count() else ""
            if "抖音号" in text and not matches(text,number):
                return "","identity"
            if path==HOME and not (verified_self or matches(shell,number) or matches(text,number)):
                return "","account_missing"
            if not allowed():
                return "","manual"
            # The homepage can live outside the work-detail micro frontend.
            # The date and metric parsers still require exact, unambiguous labels.
            state=_page_state(page.url,path,text)
            if not state and path==HOME and not home(text,first,last) and home(shell,first,last):
                text=shell
            return (text.strip() or shell.strip())[:60000],state

        async def visible(path):
            if not allowed():
                return "","manual"
            response=await page.goto(ORIGIN+path,wait_until="domcontentloaded",timeout=9000)
            if not response:
                return "","unavailable"
            state=_page_state(page.url,path,"",response.status)
            if state:
                return "",state
            preset=_preset(first,last,datetime.now(ZONE).date()) if path==HOME else ""
            for delay in (950,1000,1500,2000):
                await page.wait_for_timeout(delay)
                text,state=await panel(path)
                if state=="account_missing":
                    continue
                if state:
                    return "",state
                if path!=HOME:
                    if detail(text):
                        break
                    continue
                if home(text,first,last):
                    break
                if preset and delay<=1500 and preset in text and allowed():
                    tab=page.get_by_role("tab",name=preset,exact=True)
                    preset=""
                    if (await tab.count()==1 and await tab.is_visible() and
                            await tab.evaluate("""e=>e.getAttribute('aria-selected')==='false' &&
                                !e.closest('a,form,[disabled],[aria-disabled=true]') &&
                                !!e.closest('[role=tablist]')""") and allowed()
                            and not _page_state(page.url,path,"")):
                        await tab.click(timeout=1800)
                        text=""
            return text,state or ("" if text else "no_panel")

        values={"home":{},"details":{}}
        def finish(state):
            with get_session() as db:
                if not unchanged(db.get(model,account_id)) or not allowed():
                    return {},"risk_deferred:changed"
            if not state:
                return values,""
            if state in ("identity","account_missing","manual","login","redirect"):
                return {},"risk_deferred:"+state
            error={"limited":"访问频繁","verification":"安全验证"}.get(state,"risk_deferred:"+state)
            result=values if values["home"] or values["details"] else {}
            return {**result,"state":state},error

        try:
            page.on("response",observe)
            overview,state=await visible(HOME)
            if state:
                return finish(state)
            values["home"]=home(overview,first,last)
            for item in items:
                try:
                    path="/creator-micro/work-management/work-detail/"+item+"?enter_from=content"
                    text,state=await visible(path)
                    if state:
                        return finish(state)
                    data=detail(text)
                    if not data:
                        continue
                    values["details"][item]=data
                    tab=page.get_by_text("流量分析",exact=True)
                    if allowed() and await tab.count()==1 and await tab.is_visible():
                        if (await tab.evaluate("e=>!!e.closest('[role=tab],.semi-tabs-tab')&&!e.closest('a,form')")
                                and allowed() and not _page_state(page.url,path,"")):
                            await tab.click(timeout=1800)
                            await page.wait_for_timeout(950)
                            traffic,state=await panel(path)
                            if state:
                                return finish(state)
                            if not re.search("加载失败|页面出错|请求失败",traffic):
                                fields=detail(traffic)
                                for field in ("dou_plus","average_seconds","completion_pct","bounce_pct"):
                                    if field in fields:
                                        data.setdefault(field,fields[field])
                except Exception as exc:
                    logging.getLogger(__name__).info("creator detail stopped account=%s error=%s",account_id,type(exc).__name__)
                    return finish(await check_profile() or "interrupted")
            return finish(await check_profile())
        finally:
            page.remove_listener("response",observe)
            await runtime.browser.finish_page(identity,page)
    data,err=await runtime.engine.guarded_read_pair(account_id,kind,"creator-report:"+str(account_id),collect,empty_result={})
    if err and not data:
        reason=str(err).removeprefix("risk_deferred:")
        if reason in ("manual","identity","account_missing","changed","login","redirect"):
            return {"state":reason}
        return {"state":"guarded" if str(err).startswith("risk_deferred:") else "unavailable"}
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
        "guarded":"平台暂缓读取","manual":"账号页面正在使用","identity":"创作者账号标识不一致或不完整",
        "account_missing":"未检测到可核实的创作者账号标识","login":"创作者中心提示登录",
        "redirect":"未打开目标统计页","no_panel":"统计区域尚未加载",
        "verification":"平台要求安全验证，已暂停读取","limited":"平台限制访问，已暂停读取",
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
        note=STATES.get(status,STATES["unavailable"])
        if status=="guarded" and type(payload.get("retry_at")) is int:
            note+=datetime.fromtimestamp(payload["retry_at"],ZONE).strftime("，%m-%d %H:%M 后复查（北京时间）")
        return "创作者中心补采 · "+note+f" · 已核实作品明细 {len(payload.get('details',{}))} 条"
    except (sqlite3.Error,ValueError):
        return ""


def resume_recent(wb):
    """Resume only the latest recent unfinished request. Never recreate a delivery."""
    if _LOCK.locked() or not getattr(wb,"xhs_auto_token",None) or wb.stop_event.is_set():
        return
    now=int(time.time())
    with closing(wb.history.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='creator_reports'").fetchone():
            return
        rows=db.execute("""SELECT account,first,last,checked,payload FROM creator_reports
                           WHERE checked>=? ORDER BY checked DESC LIMIT 32""",(now-7*86400,)).fetchall()
    selected={}
    recent=set()
    for account,first,last,checked,raw in rows:
        if not re.fullmatch(r"[1-9][0-9]{0,15}/[0-9]+",account):
            continue
        try:
            payload=json.loads(raw)
            if not isinstance(payload,dict):
                continue
            # One upgrade retry for the latest empty legacy report per login.
            # Even an unsuccessful new attempt carries a reader version.
            legacy=(account not in recent and 1800<=now-checked and
                    set(payload)=={"home","details","state"} and
                    payload["home"]=={} and payload["details"]=={} and
                    payload["state"] in ("identity","guarded"))
            recent.add(account)
            if not legacy:
                if now-checked>86400:
                    continue
                if payload.get("state")=="guarded":
                    if type(payload.get("retry_at")) is not int or not checked<payload["retry_at"]<=now:
                        continue
                elif now-checked<300 or (payload and payload.get("state") not in ("waiting","reading")):
                    continue
            start=datetime.strptime(first,"%Y-%m-%d").replace(tzinfo=ZONE)
            end=datetime.strptime(last,"%Y-%m-%d").replace(tzinfo=ZONE)+timedelta(days=1)
        except (TypeError,ValueError,OverflowError):
            continue
        if start.timestamp()>now or not 0<(end-start).days<=31:
            continue
        key=("douyin",account.split("/")[0])
        if _key(wb,key,start,end-timedelta(microseconds=1))!=(account,first,last):
            continue
        if not selected:
            bounds=(start,end)
        if bounds==(start,end):
            selected[key]=(account,first,last,checked,raw)
    if selected and wb.upstream_status.status(max_age=2).get("ready"):
        report={"start":bounds[0].isoformat(),"end":bounds[1].isoformat(),
                "accounts":[{"platform":p,"account_id":a} for p,a in selected]}
        return request_insights(wb,report,resume=selected)


def request_insights(wb,report,*,resume=None):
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
                    if resume is not None and key not in retry and (
                            not found or (*args,found[0],found[1])!=resume.get(key)):
                        continue
                    if key in retry:
                        if wb.stop_event.wait(max(0,retry[key]-time.monotonic())):
                            return
                    elif resume is None and found and now-found[0] < (300 if not previous or previous.get("state") in ("reading","waiting","unavailable") else 1800):
                        continue
                    items=[str(w["item_id"]) for w in rows if w["key"]==key and re.fullmatch("[0-9]{12,24}",str(w["item_id"]))]
                    known=previous.get("details",{})
                    items.sort(key=lambda item:item in known)
                    if resume is not None and args!=resume[key][:3]:
                        continue
                    with db:
                        db.execute("INSERT OR REPLACE INTO creator_reports VALUES (?,?,?,?,?)",
                                   (*args,int(time.time()),json.dumps({**previous,"reader":2,"state":"reading"})))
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
                    payload={"home":{**previous.get("home",{}),**(result.get("home") or {})},
                             "details":known,"state":state,"reader":2}
                    if (state=="guarded" and type(result.get("retry_at")) is int
                            and "retry_at" not in previous and now<result["retry_at"]<now+86400):
                        payload["retry_at"]=result["retry_at"]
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
