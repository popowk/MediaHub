"""Structured, bounded diagnostics without raw external payloads or secrets."""
from __future__ import annotations

import errno
import http.client
import json
import re
from pathlib import Path
import socket
import sqlite3
import ssl
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
import uuid

from .xhs_traffic_status import LIST_STATUS, DETAIL_STATUS

HTTP_REASONS = {
    400: "请求参数或模型接口不兼容", 401: "认证失败：API Key 无效、缺失或过期",
    403: "服务拒绝访问：权限不足或访问受限", 404: "请求接口或模型不存在",
    408: "服务端请求超时", 413: "请求内容超过服务限制",
    422: "请求参数无法被服务处理", 429: "请求频率或额度超限",
    500: "服务端内部错误", 502: "上游网关响应异常",
    503: "服务暂不可用", 504: "上游网关超时",
    522: "代理连接源站超时", 524: "代理等待源站响应超时；若模型已启用流式请求，请检查源站首包延迟及代理是否实时转发",
}
# Only explicitly recognized application errors may be displayed verbatim.
KNOWN = {
    "invalid AI base URL": "AI Base URL 格式无效",
    "AI endpoint must use HTTPS or local HTTP": "AI 接口必须使用 HTTPS 或本机 HTTP",
    "AI model is not configured": "尚未配置 AI 模型",
    "no work observations available": "没有作品观测数据",
    "no comparable observations available": "缺少可比较的历史快照",
    "no valid observations available": "暂无有效作品指标，请先同步作品数据",
    "AI response too large": "模型响应超过 2 MiB 限制",
    "AI stream incomplete": "模型流式响应中断，报告未完整生成，未保存残缺报告",
    "AI stream error": "模型流式响应异常，请检查接口兼容性",
    "AI report was truncated": "模型输出被截断，未保存残缺报告",
    "empty AI response": "模型返回的文本为空",
    "AI response missing choices": "模型响应缺少 choices 数组",
    "AI response missing message content": "模型响应缺少 message.content",
    "invalid Feishu webhook URL": "飞书 Webhook 地址不符合官方格式",
    "invalid DingTalk webhook URL": "钉钉 Webhook 地址不符合官方格式",
    "invalid webhook provider": "不支持的机器人类型",
    "invalid destination name": "推送目标名称无效",
    "invalid destination": "Webhook 或签名配置无效",
    "invalid DM filter": "私信平台或账号筛选条件无效",
    "too many destinations": "推送目标数量超过20个",
    "select destinations": "未选择推送目标",
    "invalid message": "推送消息为空或超过长度限制",
    "unknown destination": "推送目标不存在或已删除",
    "oversized webhook response": "Webhook 响应超过 64 KiB 限制",
    "webhook rejected message": "Webhook 拒绝消息",
    "shared model name too long": "CreatorHub 共享模型 ID 最多160字符",
    "shared AI upstream settings unavailable": "CreatorHub 未返回默认文案模型设置",
    "invalid LAN settings": "局域网配置无效",
    "invalid LAN username": "用户名须为1至64字符，不包含空格或冒号",
    "no private LAN address": "未检测到本机私有 IPv4，请连接可信局域网后重试",
    "LAN requires a specific private IPv4 address": "请选择本机实际拥有的私有 IPv4 地址（10.x、172.16–31.x、192.168.x）",
    "invalid LAN password": "首次开启请输入16至128字符的管理员密码",
    "invalid LAN TLS files": "请输入本机有效的 PEM 证书及私钥文件路径",
    "invalid model configuration": "模型配置字段无效",
    "invalid API key": "API Key 格式无效",
    "configuration too long": "配置字段超过长度限制",
    "invalid control character": "配置包含不允许的控制字符",
    "base URL and model are both required": "Base URL 与模型名称必须同时填写",
    "expected JSON": "请求 Content-Type 必须为 application/json",
    "invalid body length": "请求正文长度无效",
    "invalid payload": "请求 JSON 结构无效",
    "start must precede end": "开始时间必须早于结束时间",
    "unknown platform": "不支持的平台标识",
    "invalid log level": "日志级别无效",
    "MediaHub workbench is not ready": "MediaHub 网页尚未就绪；请启动服务或查看启动日志，再打开工作台",
    "CreatorHub port already occupied": "CreatorHub 所需端口已被占用；请停止占用该端口的服务或更换端口",
    "managed tray is required": "请使用托盘模式启动 MediaHub",
    "maintenance request already pending": "已有维护任务等待处理",
    "invalid maintenance target": "更新包名称或备份编号无效",
    "maintenance confirmation required": "请确认停止服务并执行维护",
    "download and verify update first": "请先下载并校验更新包",
    "invalid backup ID": "备份编号无效或备份不存在",
    "invalid backup directory": "备份目录不存在或不安全",
    "invalid backup manifest": "备份清单无效",
    "unsafe backup contents": "备份目录存在未知文件或链接，未删除",
    "keep newest backup": "请保留最近的一份备份",
    "backup checksum mismatch": "备份文件完整性校验失败",
    "backup integrity check failed": "SQLite 备份完整性检查失败",
    "invalid backup schedule": "自动备份设置无效",
    "service port is still occupied; maintenance aborted": "服务端口仍被占用，已停止维护以保护数据",
    "update archive is missing or unsafe": "更新包不存在或文件路径不安全",
    "invalid work identity": "作品标识无效",
    "invalid work label": "标签或关联组格式无效，最多20个标签，每个40字，关联组60字",
    "work not found": "作品不存在，请先同步账号作品",
    "invalid account ID": "账号 ID 无效",
    "invalid login selection": "所选平台不支持该登录方式",
    "invalid upstream login task": "上游未返回有效的登录任务或状态",
    "unknown login task": "登录任务不存在或已过期，请重新发起",
    "invalid account metadata": "账号备注或分组格式无效（最多60字/40字）",
    "invalid account sync plan": "自动同步周期无效，请选择1、3、6、12或24小时",
    "invalid upstream progress response": "CreatorHub 返回的任务进度格式无效",
    "invalid upstream sync response": "CreatorHub 未返回有效的作品同步任务",
    "invalid update channel": "请选择正式版或测试版更新渠道",
    "update proxy must be an HTTPS prefix": "下载代理必须为有效 HTTPS 前缀，不含账号密码、查询参数或空白字符",
    "invalid report preferences": "报告类型或模型思考强度无效",
    "invalid anomaly rule": "异常提醒规则的账号、指标、阈值、时区或推送目标无效",
    "too many anomaly rules": "最多支持20条异常提醒规则",
    "anomaly rule not found": "异常提醒规则不存在",
    "invalid report schedule": "报告周期、时区、时间或筛选条件无效",
    "too many report schedules": "最多支持20个定时报告计划",
    "report schedule not found": "报告计划不存在",
    "report delivery cancelled": "报告已保存，计划已停用或服务停止，取消推送",
    "invalid custom prompt": "自定义报告要求无效或超过4000字符",
    "invalid account comparison scope": "账号对比范围无效，最多选择100个账号",
    "unknown account group": "账号分组不存在，请刷新账号列表",
    "invalid comparison mode": "不支持的周期比较方式",
    "account missing or inactive": "账号不存在、登录状态失效或当前角色不允许执行此任务",
    "invalid keywords": "请填写1至20个关键词，每个关键词最多80个字符",
    "invalid keyword limit": "每个关键词采集数量须为1至100",
    "upstream response too large": "CreatorHub 返回的数据超过1 MiB限制",
    "invalid update channel": "更新渠道无效",
    "update SHA-256 or size mismatch": "更新包大小或 SHA-256 与 GitHub 官方发布记录不符",
    "update size mismatch": "更新包下载大小与发布记录不符",
    "unsafe update archive path": "更新包包含不安全的文件路径",
    "update archive contains protected local data": "更新包包含受保护的本地数据目录",
    "update archive missing application files": "更新包缺少必需程序文件",
    "update proxy must be an HTTPS prefix": "更新代理必须使用有效 HTTPS 前缀",
    "update archive CRC mismatch": "更新包 CRC 校验失败",
}
SQL_REASONS = {
    "database is locked": "SQLite 数据库被其他事务锁定",
    "database table is locked": "SQLite 数据表被锁定",
    "unable to open database file": "SQLite 无法打开数据库文件",
    "attempt to write a readonly database": "SQLite 数据库为只读",
    "database disk image is malformed": "SQLite 数据库文件损坏",
    "database or disk is full": "SQLite 数据库或磁盘空间不足",
    "file is not a database": "文件不是有效的 SQLite 数据库",
    "no such table: accountwork": "上游数据库缺少 accountwork 作品表",
    "no such table: dmmessage": "上游数据库缺少 dmmessage 私信表",
}
PROVIDER_CODES = {
    "invalid_api_key": "服务商报告 API Key 无效",
    "model_not_found": "服务商报告模型不存在",
    "insufficient_quota": "服务商报告余额或额度不足",
    "rate_limit_exceeded": "服务商报告请求频率超限",
    "context_length_exceeded": "服务商报告上下文超限",
    "invalid_request_error": "服务商报告请求参数错误",
    "authentication_error": "服务商报告认证失败",
}
class ProviderError(RuntimeError):
    def __init__(self, code):
        self.code = code if type(code) is int else None
        super().__init__("webhook rejected message")

def service_host(url):
    try:
        p = urlsplit(url)
        return p.hostname or ""
    except (ValueError, TypeError):
        return ""

def describe(exc, component, operation, **context):
    detail = {"component": component, "operation": operation,
              "exception": type(exc).__name__, "incident": uuid.uuid4().hex[:12]}
    # Callers supply only non-secret, bounded metadata. Never include URL paths,
    # model credentials, private messages, query strings or arbitrary request bodies.
    for key in ("host", "model", "platform", "account", "stage"):
        value = context.get(key)
        if isinstance(value,str) and value:
            detail[key] = "".join(c for c in value[:160] if c.isprintable())
    reason = exc.reason if isinstance(exc, URLError) and not isinstance(exc,HTTPError) else exc
    if isinstance(exc, HTTPError):
        detail["http_status"] = exc.code
        message = HTTP_REASONS.get(exc.code, "远端服务返回 HTTP 错误")
        route=getattr(exc,"creatorhub_route",None)
        if component=="CreatorHub":
            message={400:"CreatorHub 拒绝请求",401:"CreatorHub 认证失败",403:"CreatorHub 拒绝访问",404:"CreatorHub 接口或任务不存在",409:"CreatorHub 任务或窗口冲突",422:"CreatorHub 请求参数校验失败",503:"CreatorHub 服务尚未就绪"}.get(exc.code,"CreatorHub 返回 HTTP 错误")
            if isinstance(route,str):
                detail["upstream_route"]=route
                detail["stage"]="HTTP "+route
                reason=getattr(exc,"creatorhub_reason","")
                if reason:
                    message+="："+reason
                comment_failure=getattr(exc,"creatorhub_comment_failure",None)
                if (exc.code==400 and detail.get("platform")=="douyin"
                        and re.fullmatch(r"POST /api/account-works/[0-9]+/comments/sync",route)):
                    from .xhs_stats_patch import DOUYIN_COMMENT_FAILURES
                    if isinstance(comment_failure,str) and comment_failure in DOUYIN_COMMENT_FAILURES:
                        detail["comment_failure"]=comment_failure
                        message+=" · "+DOUYIN_COMMENT_FAILURES[comment_failure]
                if not reason and "comment_failure" not in detail:
                    message+="；未返回可安全显示的具体原因，请查看 CreatorHub 日志"
        try:
            data = json.loads(exc.read(16384))
            error = data.get("error", {}) if isinstance(data,dict) else {}
            code = error.get("code") if isinstance(error,dict) else None
            if isinstance(code,str) and code in PROVIDER_CODES:
                detail["provider_code"] = code
                message += "；" + PROVIDER_CODES[code]
            elif type(code) is int:
                detail["provider_code"] = code
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
    elif isinstance(exc, ProviderError):
        message = "Webhook 接口拒绝消息"
        if exc.code is not None:
            detail["provider_code"] = exc.code
            message += f"（业务错误码 {exc.code}）"
    elif isinstance(reason, ssl.SSLCertVerificationError):
        message = "TLS 证书验证失败：检查证书信任、域名和有效期"
    elif isinstance(reason, ssl.SSLError):
        message = "TLS 握手或加密连接失败"
    elif isinstance(reason, socket.gaierror):
        message = "DNS 解析失败：无法解析服务地址"
    elif isinstance(reason, TimeoutError):
        message = "网络请求超时：服务未在规定时间内响应"
    elif isinstance(reason, ConnectionRefusedError):
        message = "连接被拒绝：检查服务是否启动及端口"
    elif isinstance(reason,http.client.RemoteDisconnected):
        message = "上游在发送 HTTP 响应前关闭连接"
    elif isinstance(reason,http.client.IncompleteRead):
        message = "上游 HTTP 响应正文不完整，连接提前中断"
    elif isinstance(reason,http.client.HTTPException):
        message = "上游 HTTP 协议或响应格式异常"
    elif isinstance(reason, ConnectionResetError):
        message = "连接被远端重置"
    elif isinstance(exc, json.JSONDecodeError):
        message = f"响应或配置不是有效 JSON（第 {exc.lineno} 行，第 {exc.colno} 列）"
    elif isinstance(exc, sqlite3.Error):
        message = SQL_REASONS.get(str(exc), "SQLite 数据库操作失败")
        name = getattr(exc,"sqlite_errorname",None)
        if name:
            detail["sqlite_error"] = name
        code = getattr(exc,"sqlite_errorcode",None)
        if type(code) is int:
            detail["sqlite_code"] = code
    elif isinstance(exc, FileNotFoundError):
        message = "所需文件或目录不存在"
    elif isinstance(exc, PermissionError):
        message = "文件或目录访问权限不足"
    elif isinstance(reason, OSError):
        code = reason.errno
        if type(code) is int:
            detail["errno"] = code
        message = {errno.ENOSPC:"磁盘空间不足", errno.EACCES:"访问权限不足",
                   errno.ECONNREFUSED:"连接被拒绝", errno.ETIMEDOUT:"连接超时",
                   errno.EADDRINUSE:"端口已被占用"}.get(code,"系统或网络 I/O 操作失败")
    elif isinstance(exc, URLError):
        message = "网络连接失败：检查代理、网络及服务地址"
    elif isinstance(exc, (ValueError, RuntimeError)) and str(exc) in KNOWN:
        message = KNOWN[str(exc)]
    elif isinstance(exc, UnboundLocalError):
        # Only retain a syntactically valid local variable name, never arbitrary exception text.
        match = re.fullmatch(r"(?:cannot access local variable '([A-Za-z_][A-Za-z0-9_]{0,63})' where it is not associated with a value|local variable '([A-Za-z_][A-Za-z0-9_]{0,63})' referenced before assignment)", str(exc))
        variable = next((x for x in match.groups() if x), None) if match else None
        message = "程序局部变量在赋值前被使用"
        if variable:
            detail["variable"] = variable
            message += f"：{variable}"
    elif isinstance(exc, KeyError):
        message = "程序或接口响应缺少必要字段"
    elif isinstance(exc, (TypeError, IndexError, AttributeError)):
        message = "程序处理的数据结构与预期不一致"
    else:
        message = "未识别的程序异常，请结合异常类型及代码位置排查"
    detail["message"] = message
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    detail["stack"] = [{"file":Path(f.filename).name,"line":f.lineno,"function":f.name}
                       for f in frames[-6:]]
    return detail

def record(logger, exc, component, operation, **context):
    detail = describe(exc,component,operation,**context)
    logger.error("failure %s",json.dumps(detail,ensure_ascii=False,separators=(",",":")))
    return detail

def display(detail):
    suffix = []
    if "http_status" in detail:
        suffix.append("HTTP " + str(detail["http_status"]))
    if "provider_code" in detail:
        suffix.append("服务错误码 " + str(detail["provider_code"]))
    suffix.append(detail["exception"])
    if detail["stack"]:
        f = detail["stack"][-1]
        suffix.append(f"{f['file']}:{f['line']}")
    return detail["message"] + " · " + " · ".join(suffix)


def task_detail(logger,task,stage,**fields):
    """Low-volume allowlisted task telemetry; never accept raw request text."""
    if task not in ("comment_collect","comment_delivery","dm_delivery","dm_send","dm_collect","dm_realtime","dm_queue_scan","work_sync","interaction_delivery","interaction_collect"):
        return
    if stage not in ("dispatch","finished","deferred","failed","unavailable"):
        if task!="work_sync" or stage not in ("snapshot_ready","ui_updated"):
            return
    data={"task":task,"stage":stage}
    for key in ("account_id","work_id","task_id","elapsed_ms","fetched","added","sent","http_status","delay_seconds","next_due","remote_http","business_code","messages","under_ten","events","queued","history_checked","history_fetched","history_deferred","history_failed","heartbeat","last_response","last_message","native_rows","verified_rows","identity_pending","heartbeats","network_failures","traffic_notes","traffic_reads","traffic_plays","traffic_impressions","traffic_saved_notes","socket_signals","sockets_observed","observed_at","persisted_changes","tabs_live","tabs_notification","tabs_explore","tabs_auth_route","tabs_other_xhs","page_eval_timeout","page_eval_failed","page_route_changed","page_write_failed","verified_categories"):
        value=fields.get(key)
        if type(value) is int and 0<=value<=10**15:
            data[key]=value
    if task=="interaction_collect" and fields.get("platform")=="douyin" and fields.get("interaction_phase")=="automation":
        from .xhs_auto_notifications import AUTO_ISSUES
        from .douyin_auto_notifications import ISSUES,READ_SOURCES
        if fields.get("douyin_read_source") in READ_SOURCES:
            data["douyin_read_source"]=fields["douyin_read_source"]
        reason=fields.get("douyin_auto_reason")
        if isinstance(reason,str) and (reason in ISSUES or reason in AUTO_ISSUES):
            data["douyin_auto_reason"]=reason
    if task=="interaction_collect" and fields.get("platform")=="xhs":
        if fields.get("interaction_phase")=="automation":
            from .xhs_auto_notifications import AUTO_ISSUES
            reason=fields.get("xhs_auto_reason")
            if isinstance(reason,str) and reason in AUTO_ISSUES:
                data["xhs_auto_reason"]=reason
            if fields.get("worker_scope")=="disjoint":
                data["worker_scope"]="disjoint"
            for field in ("snapshot_categories","http_categories"):
                count=fields.get(field)
                if type(count) is int and 0<=count<=3:
                    data[field]=count
        if fields.get("interaction_phase")=="page" and fields.get("xhs_auto_enabled") is True:
            data["xhs_auto_enabled"]=True
    if task=="dm_delivery" and fields.get("platform")=="douyin":
        status=fields.get("nickname_status")
        if status in ("conversation","linked","pending","missing","unverified","conflict"):
            data["nickname_status"]=status
        trace=fields.get("nickname_trace")
        if isinstance(trace,str) and re.fullmatch(r"[0-9a-f]{16}",trace):
            data["nickname_trace"]=trace
        members=fields.get("nickname_members")
        if isinstance(members,list) and 1<=len(members)<=20:
            if all(isinstance(m,dict) and m.keys()=={"trace","queued_at"}
                   and isinstance(m["trace"],str) and re.fullmatch(r"[0-9a-f]{16}",m["trace"])
                   and type(m["queued_at"]) is int and 0<m["queued_at"]<=10**12 for m in members):
                data["nickname_members"]=members
        if "nickname_trace" in data or "nickname_members" in data:
            for key in ("nickname_enqueued_ms","nickname_read_ms","nickname_resolved_ms","nickname_committed_ms","nickname_rendered_ms"):
                value=fields.get(key)
                if type(value) is int and 0<value<=10**15:
                    data[key]=value
    if task=="work_sync":
        for key in ("dispatched_ms","first_verified_page_ms","reader_result_ms","source_db_committed_ms",
                    "upstream_finished_ms","result_observed_ms","history_committed_ms","snapshot_ready_ms","ui_ack_ms"):
            value=fields.get(key)
            if type(value) is int and 0<value<=10**15:
                data[key]=value
    if task=="work_sync" and fields.get("platform")=="xhs":
        for key in ("traffic_pages","traffic_expected_notes","traffic_page_http","traffic_list_http","traffic_detail_http","traffic_matched_notes","traffic_visible_notes","traffic_visible_ids"):
            value=fields.get(key)
            if type(value) is int and (100<=value<=599 if key.endswith("_http") else 0<=value<=100000):
                data[key]=value
        if fields.get("traffic_list_version") in ("legacy","v2"):
            data["traffic_list_version"]=fields["traffic_list_version"]
        for key,allowed in (("traffic_list_status",LIST_STATUS),("traffic_detail_status",DETAIL_STATUS)):
            value=fields.get(key)
            if isinstance(value,str) and value in allowed:
                data[key]=value
    if type(fields.get("partial")) is bool:
        data["partial"]=fields["partial"]
    incident=fields.get("incident")
    if isinstance(incident,str) and re.fullmatch(r"[a-f0-9]{12}",incident):
        data["incident"]=incident
    from .ks_work_feed import ERRORS as KS_FAILURES
    for key,allowed in (
        ("platform",("douyin","xhs","shipinhao","kuaishou","tiktok","bilibili","instagram","twitter","facebook","youtube","rednote")),
        ("source",("api","browser","browser_fallback","protocol","native","hybrid","creator","collection")),
        ("comment_trigger",("notice","growth","recent","resume","sweep","report","manual")),
        ("comment_reason",("empty_reply","reply_incomplete","platform_hold","auth_required","creator_partial")),
        ("configured_mode",("api","browser","hybrid","auto","protocol","native","direct")),
        ("remote_stage",("navigate","get-finder-username","get-history-msg","get-new-msg","get-session-info","normalize")),
        ("defer_reason",("target_closed","kind_gap","operation_pacing","network_backoff","cooldown","probe_gap","probe_only","quiet_hours","session_rest","account_missing","auth_required","proxy_unavailable","manual_review_required","busy","already_running","unknown")),
        ("exit_reason",("rotation","receiver_stopped","superseded","eof","oversized","exception","cancelled","local_refused","invalid_response","unknown","disabled","guard","closed","navigation","platform_error","identity_changed","shutdown","response_overflow","response_idle","network_error","page_crashed","local_read_error")),
        ("native_schema",("missing_msg_list","valid_msg_list")),
        ("traffic_save_status",("saved","failed")),
        ("traffic_reason",("play_observed","read_observed","exposure_only","no_read_fields","creator_not_authorized","creator_fetch_error","creator_no_notes","not_attempted")),
        ("native_status",("connected","reconnecting","unknown")),
        ("page_state",("no_notification_page","count_page_only","notification_state_unavailable","notification_list_empty","notification_rows_seen","notification_list_unverified")),
        ("interaction_open",("local_required","requested","authenticated","logged_out","verification","unconfirmed","invalid_request","upstream_unavailable","launch_failed")),
        ("interaction_wake",("poll","socket_signal","notification_navigation")),
        ("interaction_phase",("open","page","persist","automation")),
        ("interaction_auto",("ok","partial","selector_missing","no_detail","auth_required","manual_window","guarded","unsupported","disabled","browser_error")),
        ("observation_origin",("historical_snapshot","current_observation")),
        ("failure_code",(*KS_FAILURES,"missing_identity","auth_required","verification_required","empty_feed","rate_limited","timeout","network_error","browser_error","unknown")),
        ("state",("collected","partial","empty","deferred","failed","uncertain","unavailable","busy","sent","finished","disabled","history_only","error","rate_limited","login_required","verification_required","unsupported","upstream_error","invalid_response","not_captured","unknown","connecting","subscribed","receiving","fallback","cancelled","submitted","completed","skipped","canceled","running","pending","stopped","observing","waiting","stale","no_active_accounts","draft","doing","done")),
    ):
        value=fields.get(key)
        if isinstance(value,str) and value in allowed:
            data[key]=value
    logger.info("detail %s",json.dumps(data,ensure_ascii=False,separators=(",",":")))

def runtime_detail(logger, *, version=None, revision=None, patches=None):
    """Record only version and fixed patch outcomes, never local paths or payloads."""
    data={}
    if isinstance(version,str) and re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.-]{0,79}",version):
        data["mediahub_version"]=version
    if isinstance(revision,str) and re.fullmatch(r"[a-f0-9]{40}",revision):
        data["creatorhub_revision"]=revision
    if isinstance(patches,dict):
        allowed=("applied","already_fixed","skipped_missing_or_unsafe","skipped_unrecognized_source","skipped_changed_source","failed","unknown")
        data["patches"]={key: value if isinstance(value,str) and value in allowed else "unknown"
                         for key,value in patches.items()
                         if key in ("channels_comments","channels_dm","douyin_receiver","douyin_ws","xhs_creator_fetcher","xhs_account_works","interaction_probe","xhs_auto_notifications","xhs_dm_realtime")}
    if data:
        logger.info("runtime detail %s",json.dumps(data,ensure_ascii=False,separators=(",",":")))
