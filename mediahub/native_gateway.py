"""Same-origin CreatorHub subpath adapter for the pinned upstream frontend.

No upstream files are modified or redistributed. Only known root URL prefixes
are adapted on the fly; response streaming and binary resources stay intact.
"""
from __future__ import annotations
import http.client
import json
import re
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit,unquote
from .diagnostics import record,display

PREFIX="/creatorhub"
MAX_BODY=128*1024*1024
MAX_TEXT=16*1024*1024
MAX_BUFFER=16*1024*1024
ROOTS=("/api/","/static/","/guide/")
EXACT=("/api","/static","/guide","/health")
# Match a URL beginning at a string/HTML attribute/CSS url token, never the
# /api/ portion of an external URL. Preserve quoting and original source.
ROOT_LITERAL=re.compile(r"""(?P<lead>["'\x60]|url\(\s*)(?P<root>/(?:api|static|guide)(?=/|["'\x60)?#])|/health(?=["'\x60)?#]))""")
TEXT_MIMES={"text/html","text/css","text/javascript","application/javascript","application/x-javascript","application/json"}
# Known route words only; never write query strings, credentials, arbitrary
# IDs or upstream response bodies to the shared application log.
ROUTE_WORDS=set("creatorhub api accounts account-work account-works workbench overview summary chart stats task-queue matrix hub hub-analytics media-hub browser-runtimes browser-backends browser login settings proxies progress tasks agent channels risk risk-control notifications collections comments comment-watches comment-rules comment-tasks danmaku monitors contents publish reports transcripts remix protocol health static guide start poll relogin engine transport-matrix douyin open-cli status dm inbox announcements refresh thumb projects external-browsers adspower config profiles import-account growth-watches capabilities alerts health-summary adopt-account scan trend compare export.xlsx trend.csv parse-link".split())

def safe_route(path):
    if path in ("/creatorhub/api/dm/stream","/api/dm/stream"):
        return path
    return "/"+"/".join(x if x in ROUTE_WORDS else ":id" for x in path.split("/") if x)[:240]

def gateway_log(wb,method,path,status,reason):
    # Only static reason strings or exception class names are passed here.
    wb.logger.warning("CreatorHub 网关 · %s %s · HTTP %s · %s",method,safe_route(path),status,reason)

def gateway_error(handler,wb,path,status,reason):
    gateway_log(wb,handler.command,path,status,reason)
    handler.response({"detail":reason,"error":reason},status)


# Only these stable guard signals may appear in exported task logs.
DM_DEFER_REASONS=frozenset(("kind_gap","operation_pacing","network_backoff",
    "cooldown","probe_gap","probe_only","quiet_hours","session_rest","account_missing",
    "auth_required","proxy_unavailable","manual_review_required","busy","already_running"))

def safe_dm_defer_reason(value):
    if not isinstance(value,str):
        return "unknown"
    # Do not persist arbitrary messages, account identifiers or raw payloads.
    token=value.strip().lower().split(":",1)[0].split(";",1)[0].strip()
    if token in DM_DEFER_REASONS:
        return token
    # v0.13 guarded_read_pair returns human-readable decision.reason rather
    # than decision.signal. Map its fixed prefixes without retaining suffixes.
    for prefix,reason in (
        ("尚未达到该操作最小间隔","kind_gap"),
        ("账号操作节奏等待中","operation_pacing"),
        ("账号连续操作后休息中","session_rest"),
        ("网络异常后等待再尝试","network_backoff"),
        ("账号处于平台风险冷却期","cooldown"),
        ("小红书评论 API 冷却中","cooldown"),
        ("正在抓取中","already_running"),
        ("账号处于渐进恢复阶段","probe_only"),
        ("恢复探测间隔未到","probe_gap"),
        ("当前处于夜间休眠时段","quiet_hours"),
        ("账号不存在","account_missing"),
        ("账号登录态已失效","auth_required"),
        ("账号当前绑定的代理不可用","proxy_unavailable"),
        ("代理池中该节点已停用","proxy_unavailable"),
        ("平台要求人工验证","manual_review_required"),
    ):
        if value.strip().startswith(prefix):
            return reason
    return "unknown"

def dm_sync_result(status, raw):
    """Return only bounded, non-sensitive collection diagnostics."""
    result={"http_status":status}
    try:
        data=json.loads(raw)
    except (ValueError,UnicodeError):
        return {**result,"state":"invalid_response"}
    if not isinstance(data,dict):
        return {**result,"state":"invalid_response"}
    if status>=400:
        detail=data.get("detail")
        detail=detail.lower() if isinstance(detail,str) else ""
        # Never persist the upstream message itself: it may contain private data.
        result["state"]=("login_required" if any(x in detail for x in ("登录态已失效","logged_out","missing_cookie"))
                         else "verification_required" if any(x in detail for x in ("verification_required","安全验证"))
                         else "rate_limited" if "rate_limited:" in detail else "unsupported" if any(x in detail for x in ("不支持","unsupported"))
                         else "invalid_response" if "invalid_response:" in detail
                         else "not_captured" if "未拦截到会话" in detail or "not_captured:" in detail else "unavailable" if status in (409,503)
                         else "upstream_error")
        # Only known stage names and numeric status codes may leave the adapter.
        stage=re.search(r"(?:^|; )stage=(navigate|get-finder-username|get-history-msg|get-new-msg|get-session-info|normalize)(?:;|$)",detail)
        if stage:
            result["stage"]=stage.group(1)
            remote=re.search(r"(?:^|; )remote_http=([1-5][0-9]{2})(?:;|$)",detail)
            code=re.search(r"(?:^|; )business_code=(-?[0-9]{1,12})(?:;|$)",detail)
            if remote:
                result["remote_http"]=int(remote.group(1))
            if code:
                result["business_code"]=int(code.group(1))
        return result
    for key in ("fetched","added","messages","under_ten"):
        value=data.get(key)
        if type(value) is int and 0<=value<=10000000:
            result[key]=value
    if type(data.get("partial")) is bool:
        result["partial"]=data["partial"]
    for key in ("source","configured_mode"):
        value=data.get(key)
        if isinstance(value,str) and value in ("api","browser","browser_fallback","hybrid"):
            result[key]=value
    if data.get("skipped") is True:
        result["defer_reason"]=safe_dm_defer_reason(data.get("reason"))
    if data.get("ok") is True and data.get("queued") is True:
        # Native async submission is not a completed collection; neither
        # zero counters nor acceptance prove an empty inbox.
        key=data.get("task_key")
        if isinstance(key,str) and re.fullmatch(r"dm_sync:[1-9][0-9]{0,17}",key):
            if data.get("already_running") is True:
                return {"http_status":status,"state":"deferred","defer_reason":"already_running"}
            return {"http_status":status,"state":"submitted"}
        return {"http_status":status,"state":"invalid_response"}
    result["state"]=("deferred" if data.get("skipped") is True
                     else "error" if data.get("ok") is not True
                     else "empty" if result.get("fetched")==0
                     else "collected" if result.get("fetched",0)>0 else "unknown")
    return result


def is_root_url(value):
    return isinstance(value,str) and (value.startswith(ROOTS) or value in EXACT or value.startswith(("/health?","/api?")))

def adapt_text(raw,mime):
    text=raw.decode("utf-8")
    if mime=="application/json":
        # API URLs sometimes arrive as fields rather than JS literals. Only
        # known root-relative URL values are prefixed; never rewrite arbitrary
        # substrings in user text, absolute URLs or numeric fields.
        def adapt(v):
            if isinstance(v,dict):
                return {k:adapt(x) for k,x in v.items()}
            if isinstance(v,list):
                return [adapt(x) for x in v]
            return PREFIX+v if is_root_url(v) else v
        return json.dumps(adapt(json.loads(text)),ensure_ascii=False,separators=(",",":")).encode("utf-8")
    return ROOT_LITERAL.sub(lambda m:m["lead"]+PREFIX+m["root"],text).encode("utf-8")

def embed_document(raw):
    # Style only the root HTML document. Do not alter source files, licenses,
    # branding, upstream app state or API permissions.
    marker=b"</head>"
    if marker not in raw:
        return raw
    style=Path(__file__).with_name("native_embed.css").read_bytes()
    transport=Path(__file__).with_name("native_transport.js").read_bytes()
    # Run before upstream scripts, not after deferred initialization.
    raw=re.sub(br"<head(?:\s[^>]*)?>",lambda m:m.group(0)+b'<script id="mediahub-native-transport">'+transport+b'</script>',raw,count=1,flags=re.I)
    return raw.replace(marker,b'<style id="mediahub-embed-style">'+style+b'</style>'+marker,1)

def native_request(handler,wb,access):
    if not handler.path.startswith(PREFIX+"/"):
        return False
    # Include admission, readiness probing and connection construction in the
    # error boundary; exceptions before send_response otherwise drop the socket.
    try:
        return _native_request(handler,wb,access)
    except Exception as exc:
        handler.trace_stage("gateway_exception",error=type(exc).__name__)
        try:
            route=safe_route(unquote(urlsplit(handler.path).path[len(PREFIX):]))
        except ValueError:
            route="/:invalid"
        detail=record(wb.logger,exc,"CreatorHub","网关请求处理",host="127.0.0.1",
                      stage=handler.command+" "+route)
        if not getattr(handler,"_response_started",False):
            try:
                handler.response({"detail":display(detail),"error":display(detail),"diagnostics":detail},502)
            except (BrokenPipeError,ConnectionResetError):
                pass
        handler.close_connection=True
        return True

def _native_request(handler,wb,access):
    parts=urlsplit(handler.path)
    if not parts.path.startswith(PREFIX+"/"):
        return False
    # Use the public server's exact Host, credentials and Origin policy first.
    write=handler.command not in ("GET","HEAD")
    if not handler.allowed(write=write):
        return True
    if access.lan and not access.native_lan:
        handler.response({"error":"局域网 CreatorHub 原版管理未启用"},403)
        return True
    if handler.headers.get("Sec-Fetch-Site") in ("cross-site","same-site"):
        handler.response({"error":"invalid origin"},403)
        return True
    relative=parts.path[len(PREFIX):]
    decoded=unquote(relative)
    if (parts.scheme or parts.netloc or not relative.startswith("/")
            or len(handler.path)>8192 or "\\" in decoded or "//" in decoded
            or any(c in (".","..") for c in decoded.split("/"))
            or any(ord(c)<32 or ord(c)==127 for c in decoded)
            or not (relative=="/" or relative in EXACT or relative.startswith(ROOTS))):
        gateway_error(handler,wb,decoded,404,"CreatorHub 子路径无效")
        return True
    # The original tool remains an administrator console; even when opted into
    # LAN, operations that open a host-side browser/login window stay local.
    # The read-only runtime catalog is needed by the original accounts UI.
    # Retain the host-side operation restrictions, including encoded paths.
    runtime_catalog=decoded=="/api/browser-runtimes" and handler.command in ("GET","HEAD")
    # AdsPower replaces BitBrowser in CreatorHub v0.11. Its profile listing,
    # imports, connection tests and configuration writes touch the host's
    # browser environment. Keep only the sanitized config read available.
    external_config=decoded=="/api/external-browsers/adspower/config" and handler.command in ("GET","HEAD")
    if access.lan and (decoded.startswith(("/api/login/","/api/browser/"))
                       or (decoded.startswith("/api/browser-runtimes") and not runtime_catalog)
                       or (decoded.startswith("/api/external-browsers/") and not external_config)
                       or re.match(r"^/api/accounts/[^/]+/(?:relogin|browser|browser-backend|open-browser)(?:/|$)",decoded)):
        gateway_error(handler,wb,decoded,403,"此操作需要在运行 MediaHub 的电脑上进行")
        return True
    if handler.headers.get("Upgrade") or handler.headers.get("Transfer-Encoding"):
        handler.response({"error":"unsupported transport"},400)
        return True
    try:
        length=int(handler.headers.get("Content-Length","0"))
        if not 0<=length<=MAX_BODY:
            raise ValueError()
    except ValueError:
        handler.response({"error":"invalid body length"},413)
        return True
    handler.trace_stage("upstream_health")
    if not wb.upstream_status.status(max_age=2)["ready"]:
        gateway_error(handler,wb,decoded,503,"CreatorHub 后台尚未就绪，请返回 MediaHub 查看状态")
        return True
    target=f"127.0.0.1:{wb.upstream_port}"
    dm_stream=handler.command=="GET" and decoded=="/api/dm/stream"
    # The native stream emits a heartbeat every 25 seconds. Recover a silent
    # connection without shortening ordinary API or write request timeouts.
    connection=http.client.HTTPConnection("127.0.0.1",wb.upstream_port,timeout=45 if dm_stream else 120)
    sent=False
    phase="request_body"
    try:
        headers={k:handler.headers[k] for k in ("Accept","Content-Type","Range","Last-Event-ID","X-CreatorHub-Admin-Token","X-CreatorHub-Actor","Idempotency-Key") if handler.headers.get(k)}
        # v0.11 identifies SSE clients by host and user-agent. Preserve the
        # browser identity rather than pooling every web client with the
        # MediaHub background collector.
        if decoded=="/api/dm/stream" and handler.headers.get("User-Agent"):
            headers["User-Agent"]=handler.headers["User-Agent"][:160]
        headers["Host"]=target
        headers["Accept-Encoding"]="identity"
        if handler.headers.get("Origin"):
            headers["Origin"]="http://"+target
        body=None
        if length:
            body=handler.rfile.read(length)
            if len(body)!=length:
                raise OSError("incomplete body")
            headers["Content-Length"]=str(length)
        path=urlunsplit(("","",relative,parts.query,""))
        phase="upstream_request"
        handler.trace_stage(phase)
        connection.request(handler.command,path,body=body,headers=headers)
        phase="upstream_headers"
        handler.trace_stage(phase)
        response=connection.getresponse()
        phase="upstream_body"
        handler.trace_stage(phase,expected=response.length)
        if response.status>=400:
            gateway_log(wb,handler.command,decoded,response.status,"上游接口返回错误")
        mime=response.getheader("Content-Type","").split(";",1)[0].strip().lower()
        disposition=response.getheader("Content-Disposition","").lower()
        rewrite=(mime in TEXT_MIMES and response.status!=206
                 and not disposition.startswith("attachment") and handler.command!="HEAD")
        # HTTPResponse.read(n) and read1(n) can return EOF without raising
        # IncompleteRead. Validate finite bodies before committing downstream
        # headers; preserve streaming for SSE and larger downloads.
        expected=response.length
        has_body=handler.command!="HEAD" and response.status not in (204,304) and not 100<=response.status<200
        buffered=has_body and (rewrite or mime.startswith("image/") or
                    (expected is not None and expected<=MAX_BUFFER and mime!="text/event-stream"))
        adapted=None
        if buffered:
            limit=MAX_TEXT if rewrite else MAX_BUFFER
            if expected is not None and expected>limit:
                raise ValueError("native response exceeds buffer limit")
            raw=response.read(limit+1)
            handler.trace_stage("upstream_body",upstream=len(raw))
            if len(raw)>limit:
                raise ValueError("native response exceeds buffer limit")
            if expected is not None and len(raw)!=expected:
                gateway_log(wb,handler.command,decoded,502,f"upstream body truncated: expected={expected} received={len(raw)}")
                raise http.client.IncompleteRead(b"",expected-len(raw))
            adapted=raw
        if (buffered and mime=="application/json" and handler.command=="POST"
                and re.fullmatch(r"/api/accounts/[0-9]+/dm/sync",decoded)):
            summary=dm_sync_result(response.status,raw)
            workbench_log=wb.logger.info if summary["state"]=="collected" else wb.logger.warning
            workbench_log("CreatorHub DM sync %s",json.dumps(summary,ensure_ascii=False))
        if rewrite and has_body:
            if response.getheader("Content-Encoding","identity").lower() not in ("","identity"):
                raise ValueError("unexpected compressed native text")
            if raw:
                adapted=adapt_text(raw,mime)
                if mime in ("text/javascript","application/javascript","application/x-javascript") and relative in ("/static/app.js","/static/workbench.js"):
                    # Redirect saved bookmarks and internal links to the overview.
                    adapted=adapted.replace(b"function switchTab(name, pushHistory = false) {",b"function switchTab(name, pushHistory = false) { if (name === 'collections' || name === 'notifications') name = 'overview';",1)
                if relative=="/static/workbench.js":
                    # The pinned aggregate inbox only reads cached conversations.
                    # Trigger the local, rate-limited sync when its Douyin tab opens.
                    hook=b'let ve=async()=>{let $=(v.accounts||[]).filter(te=>te.status!=="invalid");'
                    hook_code=('(0,Y.useEffect)(()=>{if(e.tab!=="hub"||n!=="inbox"||X!=="douyin"||!window.MediaHubInbox)return;'
                               'let current=true;window.MediaHubInbox.ensure().then(result=>{if(!current)return;'
                               'if(!result){V("私信同步连接失败，诊断已记录","err");return;}'
                               'if(result.running){V("私信同步仍在运行","ok");return;}'
                               'window.dispatchEvent(new Event("creatorhub:matrix:refresh"));'
                               'let rows=result.accounts||[], count=rows.reduce((total,row)=>total+(row.fetched||0),0);'
                               'if(count>0)V("私信同步完成："+count+" 个会话","ok");'
                               'else if(rows.some(row=>row.state==="login_required"))V("私信登录态已失效，请重新登录","err");'
                               'else if(rows.some(row=>row.state==="verification_required"))V("私信同步需要平台安全验证","err");'
                               'else if(rows.some(row=>row.state==="deferred"))V("私信同步受采集间隔保护","ok");'
                               'else if(rows.some(row=>row.state==="empty"))V("私信接口未返回会话，已记录诊断","ok");'
                               'else V("私信未同步成功，请查看运行日志","err");'
                               '});return()=>{current=false}},[e.tab,n,X]);').encode("utf-8")
                    if adapted.count(hook)==1:
                        adapted=adapted.replace(hook,hook_code+hook,1)
                        adapted=adapted.replace(b'.catch(()=>({items:[],unread:0}))',b'.catch(()=>null)',1)
                        adapted=adapted.replace(b'if(N(te),j(Ce),Array.isArray(_e.groups))',b'if(N(te),Ce&&j(Ce),Array.isArray(_e.groups))',1)
                    else:
                        wb.logger.warning("CreatorHub aggregate inbox hook unavailable for this asset")
                if relative=="/static/submissions.js":
                    # The upstream idempotency helper tests unprefixed routes
                    # with regexes; normalize only its matching input.
                    adapted=adapted.replace(b"function supports(path, options) {",b"function supports(path, options) { if (path.startsWith('/creatorhub/')) path=path.slice(11);",1)
                if mime=="text/html" and relative=="/":
                    adapted=embed_document(adapted)
            else:
                adapted=b""
        phase="downstream_headers"
        handler.trace_stage(phase)
        handler.send_response(response.status)
        for key,value in response.getheaders():
            low=key.lower()
            if low in ("content-type","content-disposition","content-range","accept-ranges","content-encoding"):
                if not rewrite or low not in ("content-range","accept-ranges","content-encoding"):
                    handler.send_header(key,value)
            elif low=="location":
                redirect=urlsplit(value)
                if redirect.netloc==target and redirect.scheme=="http":
                    value=PREFIX+urlunsplit(("","",redirect.path,redirect.query,redirect.fragment))
                elif not redirect.scheme and not redirect.netloc and value.startswith("/") and not value.startswith("//"):
                    value=PREFIX+value
                elif redirect.scheme or redirect.netloc:
                    continue
                handler.send_header(key,value)
        # http.client already decodes chunked framing, so never forward the
        # upstream raw length when it is chunked or when content was rewritten.
        if buffered:
            handler.send_header("Content-Length",str(len(adapted)))
        elif has_body and expected is not None:
            handler.send_header("Content-Length",str(expected))
        elif handler.command=="HEAD" and not response.chunked:
            length_header=response.getheader("Content-Length","")
            if length_header.isascii() and length_header.isdecimal():
                handler.send_header("Content-Length",length_header)
        handler.send_header("Cache-Control","no-store")
        handler.send_header("X-Content-Type-Options","nosniff")
        # Only our same-origin shell may frame the native page.
        handler.send_header("X-Frame-Options","SAMEORIGIN")
        handler.send_header("Content-Security-Policy","frame-ancestors 'self'; object-src 'none'")
        handler.send_header("Referrer-Policy","no-referrer")
        handler.send_header("Connection","close")
        handler.end_headers()
        sent=True
        handler.close_connection=True
        if has_body:
            phase="downstream_body"
            handler.trace_stage(phase)
            if buffered:
                handler.wfile.write(adapted)
                handler.trace_stage("downstream_body",written=len(adapted))
            else:
                transferred=0
                while True:
                    # Distinguish the two sockets without adding a shared
                    # trace-lock acquisition for every streamed chunk.
                    phase="upstream_body"
                    chunk=response.read1(65536)
                    if not chunk:
                        break
                    phase="downstream_body"
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
                    transferred+=len(chunk)
                    handler._trace_bytes=transferred
                handler.trace_stage("downstream_body",written=transferred)
                if expected is not None and transferred!=expected:
                    gateway_log(wb,handler.command,decoded,502,f"stream truncated: expected={expected} received={transferred}")
                    raise http.client.IncompleteRead(b"",expected-transferred)
        handler.trace_stage("complete")
    except (OSError,http.client.HTTPException,ValueError,UnicodeError) as exc:
        downstream_closed=phase in ("downstream_headers","downstream_body") and isinstance(exc,(BrokenPipeError,ConnectionResetError))
        if dm_stream and sent and mime=="text/event-stream" and response.status==200 and downstream_closed:
            # Only a failure writing to the browser is a normal stream
            # disconnect. An upstream reset must remain visible as a fault.
            handler.trace_stage("stream_client_closed",error=type(exc).__name__)
        else:
            handler.trace_stage(phase,error=type(exc).__name__)
        if not downstream_closed:
            detail=record(wb.logger,exc,"CreatorHub","网关转发",host="127.0.0.1",
                          stage=handler.command+" "+safe_route(decoded)+" "+phase)
            if not sent and not getattr(handler,"_response_started",False):
                status=504 if isinstance(exc,TimeoutError) and phase.startswith("upstream_") else 502
                handler.response({"detail":display(detail),"error":display(detail),"diagnostics":detail},status)
        handler.close_connection=True
    finally:
        connection.close()
    return True
