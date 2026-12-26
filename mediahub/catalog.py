"""Restricted CreatorHub integration: safe local catalog and account work synchronization."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import re
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
from urllib.parse import urlencode
from .ai import NoRedirect
from .metrics import PLATFORMS

def rows(source, sql, params=(), *, functions=()):
    source = Path(source).resolve()
    if not source.is_file():
        return []
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.row_factory=sqlite3.Row
        for name,arity,callback in functions:
            db.create_function(name,arity,callback,deterministic=True)
        return [dict(r) for r in db.execute(sql,params)]

def filter_platform(platform):
    if platform and platform not in PLATFORMS:
        raise ValueError("unknown platform")
    return platform

def accounts(source, platform=""):
    filter_platform(platform)
    return rows(source, """SELECT id,platform,nickname,alias,group_name,status,account_role,
                           follower_count,aweme_count FROM douyinaccount
                           WHERE platform IN ('douyin','shipinhao','xhs','kuaishou','tiktok')
                           AND (?='' OR platform=?) ORDER BY group_name,id LIMIT 2000""",
                (platform,platform))

class AccountOrder:
    """Persistent MediaHub-only display order, independent of upstream IDs."""
    def __init__(self, store):
        self.store=store
        with closing(store.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS account_display_order(
                platform TEXT NOT NULL, account_id INTEGER NOT NULL, position INTEGER NOT NULL,
                PRIMARY KEY(platform,account_id))""")

    @staticmethod
    def ordered(db, current):
        positions={(r[0],r[1]):r[2] for r in db.execute(
            "SELECT platform,account_id,position FROM account_display_order")}
        # Python's stable sort retains the existing group/id order for newly
        # discovered accounts, appended after explicitly ordered accounts.
        return sorted(current,key=lambda a:positions.get((a["platform"],a["id"]),float("inf")))

    def list(self, source, platform=""):
        filter_platform(platform)
        current=accounts(source)
        with closing(self.store.connect()) as db:
            ordered=self.ordered(db,current)
        return [a for a in ordered if not platform or a["platform"]==platform]

    def move(self, source, account_id, target_id, direction):
        if (type(account_id) is not int or type(target_id) is not int
                or account_id<=0 or target_id<=0 or account_id==target_id
                or direction not in ("up","down")):
            raise ValueError("无效的账号排序参数")
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            ordered=self.ordered(db,accounts(source))
            indices={a["id"]:i for i,a in enumerate(ordered)}
            if account_id not in indices or target_id not in indices:
                raise ValueError("账号已变化，请刷新后重试")
            i,j=indices[account_id],indices[target_id]
            # An old request must not accidentally reverse an already applied
            # move. Swapping visible neighbors preserves other filtered rows.
            if (direction=="up" and i<=j) or (direction=="down" and i>=j):
                raise ValueError("账号顺序已变化，请刷新后重试")
            ordered[i],ordered[j]=ordered[j],ordered[i]
            db.execute("DELETE FROM account_display_order")
            db.executemany("INSERT INTO account_display_order VALUES (?,?,?)",
                [(a["platform"],a["id"],pos) for pos,a in enumerate(ordered)])
        return ordered


def works(source, platform="", account="", search="", offset=0):
    filter_platform(platform)
    offset=max(0,int(offset))
    return rows(source, """SELECT platform,account_id,item_id,desc,media_type,create_time,
                           fetched_at,status,play_count,like_count,comment_count,share_count,collect_count
                           FROM accountwork WHERE platform IN ('douyin','shipinhao','xhs','kuaishou','tiktok')
                           AND (?='' OR platform=?) AND (?='' OR CAST(account_id AS TEXT)=?)
                           AND (?='' OR instr(desc,?)>0 OR item_id=?)
                           ORDER BY create_time DESC,id DESC LIMIT 101 OFFSET ?""",
                (platform,platform,account,account,search,search,search,offset))

def snapshots(store, platform, account, item):
    filter_platform(platform)
    if not platform or not account or not item:
        raise ValueError("invalid identity or source")
    with closing(store.connect()) as db:
        return [dict(r) for r in db.execute("""
            SELECT observed_at,metric,value,source FROM observation
            WHERE platform=? AND account_id=? AND item_id=?
            ORDER BY observed_at DESC,metric LIMIT 2100""",(platform,account,item))]

# CreatorHub's FastAPI errors use {"detail": ...}, rather than the AI API's
# {"error": ...}. Only known, non-sensitive reasons are retained.
UPSTREAM_DETAILS = {
    "仅指纹浏览器环境支持登录前指纹配置": "普通本地浏览器不接受登录前指纹配置",
    "浏览器环境取值无效": "浏览器环境选项无效",
    "使用比特浏览器登录时必须选择一个比特浏览器窗口": "未选择比特浏览器窗口",
    "浏览器未就绪": "CreatorHub 浏览器尚未就绪",
    "登录前指纹配置超过长度限制": "登录前指纹配置超过长度限制",
    "登录前指纹配置格式无效": "登录前指纹配置格式无效",
    "登录范围取值无效": "登录范围取值无效",
    "账号不存在": "CreatorHub 中不存在该账号",
    "task 不存在": "CreatorHub 登录任务已过期或不存在",
    "请从 CreatorHub 同源页面发起请求": "CreatorHub 拒绝非同源请求",
    "当前工作台仅供本机使用，请通过 127.0.0.1 或 localhost 访问": "CreatorHub 仅允许本机访问",
}

EXACT_REPLY_CONFLICTS = {
    "Own-work comment identity not confirmed": "未能核实作品或评论归属，请刷新评论后核对",
    "XHS API mode or note session unavailable": "请检查小红书评论 API 模式和笔记登录状态",
    "Exact reply requires configured Douyin API mode": "精确回复需要在 CreatorHub 中启用抖音 API 写入模式",
    "Existing reply reservation or task; reconcile before further sending": "这条评论已有回复任务，请先在平台核对",
    "该提交编号已用于其他内容，请核对原任务后新建提交": "该提交编号已用于其他内容，请先核对原回复任务",
    "Original reply task cannot be verified": "无法核实原回复任务，请在平台核对",
}

def upstream_error_reason(exc):
    try:
        raw=exc.read(16385)
        if len(raw)>16384:
            return ""
        data=json.loads(raw)
        value=data.get("detail") if isinstance(data,dict) else None
        if isinstance(value,str):
            if exc.code==409 and getattr(exc,"creatorhub_route","")=="POST /api/mediahub/exact-comment-reply":
                return EXACT_REPLY_CONFLICTS.get(value,"")
            if value in UPSTREAM_DETAILS:
                return UPSTREAM_DETAILS[value]
            if (exc.code==400 and re.fullmatch(r"POST /api/account-works/[0-9]+/(?:creator-)?comments/sync",
                                               getattr(exc,"creatorhub_route",""))
                    and value.startswith("抓评论失败:")):
                # Preserve only known failure categories, never the raw suffix.
                reason=value[len("抓评论失败:"):].removesuffix("(详情见服务端控制台日志)")
                if reason.startswith("未拦截到评论(") and reason.endswith(")"):
                    from .xhs_stats_patch import DOUYIN_COMMENT_FAILURES
                    code=reason[len("未拦截到评论("):-1]
                    if code in DOUYIN_COMMENT_FAILURES:
                        exc.creatorhub_comment_failure=code
                for prefixes,label in (
                    (("ks_manager_login","ks_comments_login"),"账号登录态已失效"),
                    (("ks_feed_forbidden","rate_limit","ks_comments_hold"),"平台限制或风控暂缓"),
                    (("ks_comments_entry",),"快手创作者平台未确认作品评论入口"),
                    (("ks_comments_response",),"快手创作者平台未确认评论响应"),
                    (("ks_comments_shape",),"快手创作者平台未确认评论正文"),
                    (("ks_comments_scope","ks_manager_"),"快手创作者平台未确认作品归属"),
                    (("douyin_api_comments:api_missing_cookie","douyin_api_comments:logged_out","douyin_api_comments:http_401"),"抖音评论接口缺少登录信息"),
                    (("douyin_api_comments:verification_required","douyin_api_comments:risk_"),"抖音评论接口需要验证或处于冷却期"),
                    (("douyin_api_comments:",),"抖音评论接口读取失败"),
                    (("未拦截到评论(",),"抖音作品页未收到可核实的评论列表，请检查登录和评论区加载情况"),
                    (("打开作品页失败: TargetClosedError(","打开作品页失败:TargetClosedError("),"读取评论时浏览器页面已关闭"),
                    (("打开作品页失败:",),"作品页打开或加载失败"),
                    (("未拦截到评论响应",),"未捕获评论接口响应"),
                    (("视频号评论作品归属未确认",),"视频号评论作品归属未确认"),
                    (("视频号评论管理页复查：有带作品标识的候选，未确认目标入口",),"视频号管理页有作品候选，未确认目标入口"),
                    (("视频号评论管理页复查：未识别到带作品标识的选项或可见评论按钮",),"视频号管理页未识别到作品选项或评论按钮"),
                    (("视频号评论管理页滚动后仍无可见评论入口",),"视频号评论管理页滚动后仍未找到可见入口（不等于无评论）"),
                    (("视频号评论入口未找到可见评论按钮",),"视频号网页未找到可见评论按钮，未能确认评论（不等于无评论）"),
                    (("视频号评论入口缺少明确作品标识",),"视频号评论按钮缺少明确作品标识"),
                    (("视频号评论入口作品标识不匹配",),"视频号评论入口作品标识不匹配"),
                    (("视频号评论入口存在多个候选按钮",),"视频号评论入口存在多个候选按钮"),
                    (("视频号评论入口点击前已变化",),"视频号评论入口点击前已变化"),
                    (("视频号评论入口点击失败",),"视频号评论入口点击失败"),
                    (("视频号评论入口扫描不完整",),"视频号评论入口扫描不完整"),
                    (("视频号评论入口未确认",),"未定位到可确认归属的作品评论入口"),
                    (("视频号已打开目标评论入口但未捕获评论响应",),"已打开目标作品评论入口，未捕获评论接口响应"),
                    (("视频号评论响应结构异常",),"视频号评论响应结构异常"),
                    (("视频号评论接口返回失败",),"视频号评论接口返回失败"),
                    (("视频号评论读取不完整",),"视频号评论读取不完整"),
                    (("打开评论页失败:",),"打开评论页失败"),
                    (("logged_out:","账号登录态已失效"),"账号登录态已失效"),
                    (("账号代理不可用",),"账号代理不可用"),
                    (("verification_required:","安全验证"),"需要安全验证"),
                    (("rate_limited:","risk_","cooldown"),"平台限制或风控暂缓"),
                    (("尚未连接本机微信视频号通道",),"视频号协议通道未连接"),
                ):
                    if reason.startswith(prefixes):
                        return label
                return "上游评论采集失败（未识别的原因）"
            # Dynamic suffixes can contain account names, paths or other secrets.
            if value.startswith("浏览器环境不可用："):
                known={
                    "未注册可用的 Fingerprint Chromium 内核":"未注册可用的浏览器内核",
                    "内核运行时已停用":"浏览器内核已停用",
                    "请先配置比特浏览器 Local API 地址":"未配置比特浏览器 Local API",
                    "不支持的浏览器后端":"不支持的浏览器后端",
                }
                return "浏览器环境不可用："+known.get(value.split("：",1)[1],"请检查 CreatorHub 浏览器配置及启动日志")
            if value.startswith(("已有账号浏览器窗口打开","已有")) and "登录" in value and exc.code==409:
                return "已有浏览器或登录窗口占用，请先完成或关闭原窗口"
            if value.startswith("该比特浏览器窗口已绑定") and exc.code==409:
                return "该浏览器窗口已绑定其他账号，请选择正确账号重新登录"
        if isinstance(value,list):
            return "CreatorHub 请求参数校验失败，请检查接口版本"
    except (OSError,ValueError,TypeError,AttributeError):
        pass
    return ""

def call(port, path, payload=None, method="POST", *, timeout=25, idempotency_key=None, reply_token=None, xhs_auto_token=None):
    # No arbitrary URLs, external requests, redirects, or inherited proxy settings.
    headers={"Accept":"application/json"}
    if idempotency_key is not None:
        if not re.fullmatch(r"[a-f0-9]{32}",idempotency_key):
            raise ValueError("invalid submission key")
        headers["Idempotency-Key"]=idempotency_key
    if reply_token is not None:
        from .exact_comment_reply import ROUTE,TOKEN_HEADER
        if path!=ROUTE or method!="POST" or not isinstance(reply_token,str) or not re.fullmatch(r"[a-f0-9]{64}",reply_token):
            raise ValueError("invalid private reply bridge")
        headers[TOKEN_HEADER]=reply_token
    if xhs_auto_token is not None:
        from .xhs_auto_notifications import ROUTE,DOUYIN_ROUTE,TOKEN_HEADER
        if (method!="POST" or not any(re.fullmatch(re.escape(route)+r"\?account_id=[1-9]\d{0,15}",path)
                                     for route in (ROUTE,DOUYIN_ROUTE,"/api/mediahub/report-read"))
                or not isinstance(xhs_auto_token,str) or not re.fullmatch(r"[a-f0-9]{64}",xhs_auto_token)):
            raise ValueError("invalid private notification bridge")
        headers[TOKEN_HEADER]=xhs_auto_token
    if payload is not None:
        headers["Content-Type"]="application/json"
    req=Request(f"http://127.0.0.1:{int(port)}"+path,
                data=json.dumps(payload,ensure_ascii=False).encode("utf-8") if payload is not None else None,
                headers=headers,method=method)
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open(req,timeout=timeout) as response:
            raw=response.read(1024*1024+1)
    except HTTPError as exc:
        # The caller only supplies internal allowlisted routes. Exclude query
        # parameters (including login task IDs) from diagnostic output.
        exc.creatorhub_route=method+" "+path.split("?",1)[0]
        try:
            exc.creatorhub_reason=upstream_error_reason(exc)
        finally:
            exc.close()
        raise
    if len(raw)>1024*1024:
        raise ValueError("upstream response too large")
    return json.loads(raw)

def open_xhs_notifications(source, port, account_id):
    """Open a fixed official page in an active XHS read-profile only."""
    if type(account_id) is not int or account_id<=0 or account_id>2**53-1:
        raise ValueError("请选择有效的小红书账号")
    if not any(row["id"]==account_id and row["status"]=="active" for row in accounts(source,"xhs")):
        raise ValueError("小红书账号不存在或未启用")
    # Use CreatorHub's safe session indicator; never query or copy its cookies.
    inventory=call(port,"/api/accounts?platform=xhs",method="GET")
    if not isinstance(inventory,list):
        raise RuntimeError("invalid CreatorHub account inventory")
    matched=[a for a in inventory if isinstance(a,dict) and type(a.get("id")) is int
             and a["id"]==account_id and a.get("platform")=="xhs" and a.get("status")=="active"]
    if len(matched)!=1 or matched[0].get("has_read_login") is not True:
        raise ValueError("该账号缺少小红书主站登录态；仅登录创作者后台不能读取互动通知")
    query=urlencode({"url":"https://www.xiaohongshu.com/notification"})
    result=call(port,f"/api/accounts/{account_id}/open-browser?{query}",{},timeout=40)
    if not isinstance(result,dict) or result.get("ok") is not True or result.get("login_scope")!="read":
        raise RuntimeError("unconfirmed account browser")
    state=result.get("login_state")
    if result.get("logged_out") is True:
        state="logged_out"
    if state not in ("authenticated","logged_out","verification"):
        state="unconfirmed"
    return {"login_state":state}


def sync_account(source, port, account_id):
    if type(account_id) is not int or account_id<=0:
        raise ValueError("invalid account ID")
    if not any(r["id"]==account_id and r["status"]=="active" for r in accounts(source)):
        raise ValueError("account missing or inactive")
    result=call(port,f"/api/accounts/{account_id}/works/sync?async_mode=true",{})
    if not isinstance(result,dict) or result.get("ok") is not True or result.get("queued") is not True or result.get("task_key")!=f"works_sync:{account_id}":
        raise ValueError("invalid upstream sync response")
    return {"accepted":True}

LOGIN_ROUTES = {"douyin":"browser","xhs":"xhs","kuaishou":"kuaishou",
                "shipinhao":"shipinhao","tiktok":"tiktok"}
CREATOR_ROUTES = {"douyin":"creator","xhs":"xhs-creator","kuaishou":"kuaishou-creator"}
LOGIN_STATES = {"opening","waiting","verification","persisted","confirmed","expired","error"}

def account_exists(source, account_id):
    if type(account_id) is not int or account_id<=0:
        raise ValueError("invalid account ID")
    if not any(a["id"]==account_id for a in accounts(source)):
        raise ValueError("account missing or inactive")

def login_start(source,port,payload):
    account=payload.get("account_id")
    if account is not None:
        account_exists(source,account)
        path=f"/api/accounts/{account}/relogin/start?scope=auto"
    else:
        platform=filter_platform(payload.get("platform",""))
        scope=payload.get("scope","read")
        if platform not in LOGIN_ROUTES or scope not in ("read","creator"):
            raise ValueError("invalid login selection")
        route=CREATOR_ROUTES.get(platform) if scope=="creator" else LOGIN_ROUTES[platform]
        if route is None:
            raise ValueError("invalid login selection")
        path=f"/api/login/{route}/start"
    # An empty JSON object is a non-null fingerprint override in the pinned
    # FastAPI login API, and fails for the normal local browser. Omit the body.
    result=call(port,path,method="POST")
    task=result.get("task_id") if isinstance(result,dict) else None
    if not isinstance(task,str) or not re.fullmatch(r"[0-9a-f]{32}",task):
        raise ValueError("invalid upstream login task")
    return {"task_id":task,"status":"opening"}

def login_poll(port,task):
    if not isinstance(task,str) or not re.fullmatch(r"[0-9a-f]{32}",task):
        raise ValueError("invalid upstream login task")
    result=call(port,"/api/login/browser/poll?task_id="+task,method="GET")
    if not isinstance(result,dict) or result.get("status") not in LOGIN_STATES:
        raise ValueError("invalid upstream login task")
    # Do not relay environment, proxy details, cookies or arbitrary upstream error text.
    state=result["status"]
    profile=result.get("profile_status")
    return {"status":state,"profile_status":profile if profile in ("invalid","error","deferred","ok") else ""}

def account_meta(source,port,payload):
    account=payload.get("account_id")
    account_exists(source,account)
    alias=payload.get("alias","")
    group=payload.get("group_name","")
    if not isinstance(alias,str) or not isinstance(group,str) or len(alias)>60 or len(group)>40:
        raise ValueError("invalid account metadata")
    call(port,f"/api/accounts/{account}/meta",{"alias":alias.strip(),"group_name":group.strip()},method="PUT")
    return {"saved":True}
