"""Restricted CreatorHub integration: safe local catalog and two authorized read tasks."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import re
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
from .ai import NoRedirect
from .metrics import PLATFORMS

def rows(source, sql, params=()):
    source = Path(source).resolve()
    if not source.is_file():
        return []
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.row_factory=sqlite3.Row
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

def jobs(source, platform=""):
    filter_platform(platform)
    return rows(source, """SELECT id,platform,account_id,keywords,status,current_step,content_count,
                           comment_count,error_count,created_at,finished_at FROM keywordcollectionjob
                           WHERE source_type='keyword' AND platform IN ('douyin','shipinhao','xhs','kuaishou','tiktok')
                           AND (?='' OR platform=?) ORDER BY id DESC LIMIT 100""",(platform,platform))

def results(source, job_id):
    return rows(source, """SELECT c.platform,c.keyword,c.aweme_id,c.desc,c.author_name,c.media_type,
                            c.create_time,c.like_count,c.comment_count,c.collected_comment_count
                            FROM keywordcollectioncontent c JOIN keywordcollectionjob j ON j.id=c.job_id
                            WHERE j.id=? AND j.source_type='keyword'
                            AND j.platform IN ('douyin','shipinhao','xhs','kuaishou','tiktok')
                            ORDER BY c.id DESC LIMIT 200""",(int(job_id),))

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
def upstream_error_reason(exc):
    try:
        raw=exc.read(16385)
        if len(raw)>16384:
            return ""
        data=json.loads(raw)
        value=data.get("detail") if isinstance(data,dict) else None
        if isinstance(value,str):
            if value in UPSTREAM_DETAILS:
                return UPSTREAM_DETAILS[value]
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

def call(port, path, payload=None, method="POST"):
    # No arbitrary URLs, external requests, redirects, or inherited proxy settings.
    headers={"Accept":"application/json"}
    if payload is not None:
        headers["Content-Type"]="application/json"
    req=Request(f"http://127.0.0.1:{int(port)}"+path,
                data=json.dumps(payload,ensure_ascii=False).encode("utf-8") if payload is not None else None,
                headers=headers,method=method)
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open(req,timeout=25) as response:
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

def sync_account(source, port, account_id):
    if type(account_id) is not int or account_id<=0:
        raise ValueError("invalid account ID")
    if not any(r["id"]==account_id and r["status"]=="active" for r in accounts(source)):
        raise ValueError("account missing or inactive")
    result=call(port,f"/api/accounts/{account_id}/works/sync?async_mode=true",{})
    if not isinstance(result,dict) or result.get("ok") is not True or result.get("queued") is not True or result.get("task_key")!=f"works_sync:{account_id}":
        raise ValueError("invalid upstream sync response")
    return {"accepted":True}

def keyword_task(source,port,payload):
    platform=filter_platform(payload.get("platform",""))
    if not platform:
        raise ValueError("unknown platform")
    account=payload.get("account_id")
    keywords=payload.get("keywords")
    limit=payload.get("limit",20)
    if not isinstance(keywords,list) or not 1<=len(keywords)<=20 or any(
            not isinstance(k,str) or not 1<=len(k.strip())<=80 for k in keywords):
        raise ValueError("invalid keywords")
    if type(limit) is not int or not 1<=limit<=100:
        raise ValueError("invalid keyword limit")
    if not (platform=="shipinhao" and account is None):
        if type(account) is not int or not any(r["id"]==account and r["status"]=="active"
                and r["account_role"]!="publish" for r in accounts(source,platform)):
            raise ValueError("account missing or inactive")
    result=call(port,"/api/collections",{"platform":platform,"account_id":account,
                "source_type":"keyword","keywords":list(dict.fromkeys(k.strip() for k in keywords)),
                "max_contents_per_keyword":limit,"max_comments_per_content":0,
                "include_replies":False,"download_media":False,"download_keywords":[]})
    return {"accepted":True,"job_id":result.get("id") if isinstance(result,dict) else None}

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
