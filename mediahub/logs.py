"""Bounded, searchable local diagnostics; no arbitrary file access."""
from __future__ import annotations

from pathlib import Path
import re
import json
import time

from .xhs_traffic_status import traffic_issue


LOG_PAGE_DEFAULT=1000
LOG_PAGE_MAX=2000


def page_limit(value):
    if not isinstance(value,str) or not re.fullmatch(r"[0-9]{1,6}",value):
        return LOG_PAGE_DEFAULT
    return min(LOG_PAGE_MAX,max(1,int(value)))


class Logs:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def files(self):
        found=[]
        for p in self.directory.glob("workbench.log*"):
            if not re.fullmatch(r"workbench\.log(?:\.(?:[1-9]|1[0-9]|20))?",p.name):
                continue
            try:
                if p.is_file() and not p.is_symlink():
                    found.append((p.stat().st_mtime,p))
            except OSError:
                # A rotating log can disappear between directory listing and stat.
                continue
        return [p for _,p in sorted(found,key=lambda item:item[0])]

    def read(self, query="", level="", limit=LOG_PAGE_DEFAULT, mode="all", task=""):
        if mode not in ("all","normal","detail"):
            raise ValueError("invalid log mode")
        if task not in ("","comment_collect","comment_delivery","dm_collect","dm_realtime","dm_queue_scan","dm_delivery","dm_send","work_sync","interaction_delivery","interaction_collect") or (task and mode=="normal"):
            raise ValueError("invalid log task")
        if level not in ("","INFO","WARNING","ERROR"):
            raise ValueError("invalid log level")
        needle = query[:200].casefold()
        count=min(max(int(limit),1),LOG_PAGE_MAX)
        rows = []
        incidents=set()
        for path in reversed(self.files()):
            try:
                with path.open("rb") as f:
                    start=max(0,f.seek(0,2)-1048576)
                    if start:
                        f.seek(start-1)
                        if f.read(1)!=b"\n":
                            f.readline(1048576)
                    else:
                        f.seek(0)
                    lines = f.read(1048576).decode("utf-8",errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                diagnostic = bool(re.search(r" (?:INFO|WARNING|ERROR) (?:detail |runtime detail |interaction detail |failure |HTTP trace |CreatorHub inbox sync )",line))
                if mode == "detail" and not diagnostic:
                    continue
                if mode == "normal" and re.search(r" (?:INFO|WARNING|ERROR) (?:interaction )?detail ",line):
                    continue
                if task:
                    prefix=" INFO detail "
                    marker=line.find(prefix)
                    native=marker<0 and task=="interaction_collect"
                    if native:
                        prefix=" INFO interaction detail "
                        marker=line.find(prefix)
                    if marker>=0:
                        try:
                            event=json.loads(line[marker+len(prefix):])
                        except (ValueError,TypeError,RecursionError):
                            continue
                        if not isinstance(event,dict) or (not native and event.get("task")!=task):
                            continue
                        incident=event.get("incident")
                        if isinstance(incident,str) and re.fullmatch(r"[a-f0-9]{12}",incident):
                            incidents.add(incident)
                    else:
                        failure_marker=line.find(" ERROR failure ")
                        if failure_marker<0:
                            continue
                        try:
                            event=json.loads(line[failure_marker+len(" ERROR failure "):])
                        except (ValueError,TypeError):
                            continue
                        incident=event.get("incident") if isinstance(event,dict) else None
                        if not isinstance(incident,str) or incident not in incidents:
                            continue
                if needle and needle not in line.casefold():
                    continue
                if level and f" {level} " not in line:
                    continue
                rows.append(line[:4000])
                if len(rows)>=count:
                    return rows
        return rows

    def prune(self, days=7):
        cutoff = time.time()-days*86400
        count = 0
        for path in self.files():
            if path.name == "workbench.log":
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    count += 1
            except OSError:
                pass
        return count

    def clear(self, logger):
        # Close/reopen via the existing handler, serialize with log writes.
        handlers = [h for h in logger.handlers if getattr(h,"baseFilename",None)]
        for h in handlers:
            h.acquire()
        try:
            for h in handlers:
                if h.stream:
                    h.stream.close()
                    h.stream = None
            for p in self.files():
                p.unlink(missing_ok=True)
        finally:
            for h in reversed(handlers):
                h.release()


_ISSUE_LINE=re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:[,.]\d{1,6})? (INFO|WARNING|ERROR) (.*)$")
_PLATFORMS={"xhs":"小红书","douyin":"抖音","shipinhao":"视频号","kuaishou":"快手","tiktok":"TikTok",
            "bilibili":"哔哩哔哩","instagram":"Instagram","twitter":"X","facebook":"Facebook","youtube":"YouTube","rednote":"RedNote"}
_TASKS={"comment_collect":"评论采集","comment_delivery":"评论推送","dm_collect":"私信采集","dm_realtime":"私信实时接收",
        "dm_queue_scan":"私信通知队列","dm_delivery":"私信推送","dm_send":"私信发送","work_sync":"作品同步",
        "interaction_delivery":"互动推送","interaction_collect":"互动通知"}
_OPERATIONS={"作品评论接收":"评论采集","打开小红书通知页":"互动通知","私信接收":"私信采集","互动通知推送":"互动推送"}
_PAGE_ISSUES={"no_notification_page":"未看到通知页","count_page_only":"仅看到计数页",
              "notification_state_unavailable":"通知页已打开但读取不到列表",
              "notification_list_unverified":"通知列表有内容但未识别"}
_HTTP_ISSUES={"count_shape":"仅看到未读计数结构，未见通知明细","invalid":"通知响应不是有效数据",
              "rejected":"通知响应被拒绝","unknown":"通知响应结构未识别","oversized":"通知响应超过诊断大小上限",
              "read_timeout":"读取通知响应超时","read_error":"读取通知响应失败","backlog":"通知响应积压"}
_LAUNCH_ISSUES={"local_required":"当前不是本机访问","logged_out":"通知页账号未登录","verification":"通知页要求平台验证",
                "unconfirmed":"通知页打开结果未确认","invalid_request":"打开通知页的前置条件未满足",
                "upstream_unavailable":"账号浏览器服务不可用","launch_failed":"打开通知页失败"}
from .ks_work_feed import ERRORS as _KS_WORK_ISSUES
_REASONS={**_KS_WORK_ISSUES,"auth_required":"需要登录","login_required":"需要登录","verification_required":"需要平台验证",
          "rate_limited":"触发限流","timeout":"请求超时","network_error":"网络异常","browser_error":"浏览器异常",
          "invalid_response":"返回格式异常","upstream_error":"上游错误","unsupported":"不支持",
          "proxy_unavailable":"代理不可用","missing_identity":"缺少账号身份","not_captured":"未采集到结果","empty_feed":"未返回作品或列表数据"}
_NEGATIVE={"failed","error","unavailable","uncertain","login_required","verification_required",
           "rate_limited","invalid_response","upstream_error","not_captured"}


_CHANNELS_PATCH_ISSUES={
    "skipped_unrecognized_source":"评论适配未应用：未识别的源码版本",
    "skipped_missing_or_unsafe":"评论适配未应用：源文件缺失或路径异常",
    "skipped_changed_source":"评论适配未应用：源文件已变化",
    "failed":"评论适配失败",
}
_CHANNELS_READ_ISSUES={
    "CreatorHub 拒绝请求：视频号管理页有作品候选，未确认目标入口":"HTTP 400 · 管理页有作品候选，未确认目标评论入口",
    "CreatorHub 拒绝请求：视频号管理页未识别到作品选项或评论按钮":"HTTP 400 · 管理页未识别到作品选项或评论按钮",
    "CreatorHub 拒绝请求：视频号评论管理页滚动后仍未找到可见入口（不等于无评论）":"HTTP 400 · 已到评论管理页，滚动后仍未找到入口",
    "CreatorHub 拒绝请求：视频号网页未找到可见评论按钮，未能确认评论（不等于无评论）":"HTTP 400 · 未找到评论入口",
    "CreatorHub 拒绝请求：视频号评论按钮缺少明确作品标识":"HTTP 400 · 评论入口缺少作品标识",
    "CreatorHub 拒绝请求：视频号评论入口作品标识不匹配":"HTTP 400 · 评论入口作品不匹配",
    "CreatorHub 拒绝请求：视频号评论入口存在多个候选按钮":"HTTP 400 · 评论入口不唯一",
    "CreatorHub 拒绝请求：已打开目标作品评论入口，未捕获评论接口响应":"HTTP 400 · 入口已打开，未收到评论响应",
    "CreatorHub 拒绝请求：视频号评论作品归属未确认":"HTTP 400 · 评论作品归属未确认",
}


def log_issue_summary(lines, max_groups=20):
    """Summarize the selected lines, never return bodies or arbitrary fields."""
    groups={}
    seen_incidents=set()
    seen_observations=set()
    verified_lists={}

    def ranked(line):
        match=_ISSUE_LINE.match(line)
        if not match:
            return False
        if match.group(2)=="ERROR" and match.group(3).startswith("failure "):
            return 2
        # HTTP observations can be emitted on the next tick and exported
        # newest first. Process automation results before those observations.
        return int(match.group(3).startswith("detail ") and '"interaction_auto"' in line)

    # A structured failure and its corresponding task can report the same incident.
    for line in sorted(lines,key=ranked,reverse=True):
        match=_ISSUE_LINE.match(line)
        if not match:
            continue
        stamp,level,rest=match.groups()
        prefix=next((p for p in ("detail ","failure ","interaction detail ","runtime detail ") if rest.startswith(p)),"")
        failure=prefix=="failure "
        native=prefix=="interaction detail "
        event={}
        if prefix:
            try:
                raw=json.loads(rest[len(prefix):])
                event=raw if isinstance(raw,dict) else {}
            except (ValueError,RecursionError):
                pass
        platform_id=event.get("platform")
        platform=_PLATFORMS.get(platform_id,"—") if isinstance(platform_id,str) else "—"
        task="interaction_collect" if native else event.get("task")
        operation=event.get("operation")
        area=(_TASKS.get(task) if isinstance(task,str) else None) or (_OPERATIONS.get(operation) if isinstance(operation,str) else None) or "其他环节"
        reason=None
        page=event.get("page_state")
        launch=event.get("interaction_open")
        code=event.get("http_status")
        if task=="interaction_collect" and event.get("observation_origin")=="historical_snapshot":
            # Retained snapshots are useful context in the detail log, not
            # fresh incidents reported again on every restart.
            continue
        if prefix=="runtime detail ":
            patches=event.get("patches")
            status=patches.get("channels_comments") if isinstance(patches,dict) else None
            if not isinstance(status,str) or status not in _CHANNELS_PATCH_ISSUES:
                continue
            platform,area,reason="视频号","评论适配",_CHANNELS_PATCH_ISSUES[status]
        elif (failure and platform_id=="douyin" and operation in ("作品评论接收","作品评论同步") and code==400
              and isinstance(event.get("comment_failure"),str)):
            from .xhs_stats_patch import DOUYIN_COMMENT_FAILURES
            label=DOUYIN_COMMENT_FAILURES.get(event["comment_failure"])
            reason="HTTP 400 · "+label if label else "HTTP 400"
        elif (failure and platform_id=="shipinhao" and operation=="作品评论接收" and code==400
              and isinstance(event.get("message"),str) and event["message"] in _CHANNELS_READ_ISSUES):
            reason=_CHANNELS_READ_ISSUES[event["message"]]
        elif (task=="dm_realtime" and platform_id=="xhs" and event.get("source")=="native"
              and event.get("native_phase") in ("unconfirmed","received")):
            if type(event.get("dm_failed")) is int and event["dm_failed"]>0:
                reason="私信会话已变化，历史读取失败"
            elif type(event.get("dm_partial")) is int and event["dm_partial"]>0:
                reason="私信历史未覆盖会话最新消息"
            elif event.get("native_phase")=="unconfirmed" and event.get("dm_list")=="unconfirmed":
                reason="私信唤醒后未确认最新会话列表"
        elif task=="interaction_collect" and isinstance(launch,str) and launch in _LAUNCH_ISSUES:
            reason=_LAUNCH_ISSUES[launch]
        elif task=="interaction_collect" and event.get("interaction_phase")=="automation":
            auto=event.get("interaction_auto")
            owner,verified=event.get("account_id"),event.get("verified_rows")
            if (platform_id=="douyin" and auto=="ok" and event.get("stage")=="finished"
                    and level=="INFO" and type(owner) is int and owner>0
                    and type(verified) is int and verified>0):
                verified_lists[owner,stamp]=verified
            if isinstance(auto,str):
                reason={"selector_missing":"自动接收未识别通知分类","no_detail":"自动接收未确认通知明细",
                        "partial":"自动接收仅确认部分分类","auth_required":"自动接收需要主站登录",
                        "guarded":"自动接收受平台或风控限制","unsupported":"自动接收通道未就绪",
                        "browser_error":"自动接收浏览器错误"}.get(auto)
            if platform_id in ("xhs","douyin") and reason:
                from .xhs_auto_notifications import AUTO_ISSUES,PACING_SIGNALS
                detail=event.get(platform_id+"_auto_reason")
                issues=AUTO_ISSUES
                if platform_id=="douyin":
                    from .douyin_auto_notifications import ISSUES
                    issues={**issues,**ISSUES,"login_missing":"抖音主站登录态不可用"}
                    if detail=="panel_only":
                        continue
                signal=event.get("defer_reason")
                if detail=="account_guard" and signal=="busy" and auto=="guarded":
                    continue  # A local slot is occupied. No site request was made.
                if detail=="preflight" and isinstance(signal,str) and signal in PACING_SIGNALS:
                    continue  # ordinary local scheduling, not a platform incident
                if isinstance(detail,str) and detail in issues:
                    reason=issues[detail]
                    if detail=="preflight" and isinstance(signal,str):
                        reason={"cooldown":"平台风险冷却中","manual_review_required":"账号需要人工验证",
                                "network_backoff":"账号读取处于网络退避","auth_required":"账号登录已失效",
                                "proxy_unavailable":"账号代理不可用"}.get(signal,reason)
                    remote=event.get("remote_http")
                    if detail=="platform_http" and type(remote) is int and 400<=remote<=599:
                        reason+="（HTTP "+str(remote)+"）"
        elif task=="interaction_collect" and isinstance(page,str):
            positive=lambda key:type(event.get(key)) is int and event[key]>0
            if positive("page_write_failed"):
                reason="已识别互动明细，但写入未确认"
            elif page in ("no_notification_page","count_page_only") and positive("tabs_auth_route") and not positive("tabs_notification"):
                reason="只看到登录或验证相关页面，未看到通知页"
            elif (platform_id=="xhs" and event.get("xhs_auto_enabled") is True
                  and page in ("no_notification_page","count_page_only")):
                # Automatic reads use short-lived tabs. Not seeing one between
                # scheduled reads is expected; the bridge logs each attempt.
                continue
            elif page=="no_notification_page" and type(event.get("tabs_live")) is int and event["tabs_live"]==0:
                reason="账号浏览器没有存活页面"
            elif page=="no_notification_page" and positive("tabs_other_xhs"):
                reason="看到小红书其他页面，未看到通知页"
            elif page=="notification_state_unavailable" and positive("page_eval_timeout"):
                reason="通知页已打开，读取超时"
            elif page=="notification_state_unavailable" and positive("page_eval_failed"):
                reason="通知页已打开，读取失败"
            else:
                reason=_PAGE_ISSUES.get(page)
        elif (task=="dm_collect" and platform_id=="shipinhao" and event.get("remote_stage")=="get-finder-username"
              and event.get("state") in ("login_required","upstream_error") and code==400
              and event.get("remote_http") in (200,201) and type(event.get("business_code")) is int
              and event["business_code"] in (300334,300342)):
            reason=("视频号登录已失效" if event["state"]=="login_required" else "视频号身份读取失败，请检查登录状态")
            reason+="（"+str(event["business_code"])+"）"
        elif type(code) is int and 400<=code<=599 and prefix:
            reason="HTTP "+str(code)
        elif task=="interaction_collect" and platform_id=="douyin" and isinstance(event.get("douyin_panel_state"),str):
            reason={"unverified":"互动面板已打开，但没有识别出可确认的明细",
                    "unavailable":"互动面板读取未成功","incomplete":"互动面板超出本次读取范围"}.get(event.get("douyin_panel_state"))
        elif native:
            schema=event.get("schema_kind")
            if platform_id=="douyin" and event.get("http_observation")=="request_failed":
                reason="通知列表请求失败，未确认完整响应"
            elif platform_id=="douyin" and schema=="count_shape" and event.get("category")=="unread_count":
                # A healthy count poll is not another failure when this account
                # already had a detail response or a separate transport error.
                if event.get("detail_request") in ("response_seen","failed") or event.get("panel_details_seen") is True:
                    continue
                fields=event.get("count_fields")
                if (isinstance(fields,dict) and fields.get("interactive_group")==["array"]
                        and "unread_count" not in fields and "unreadCount" not in fields):
                    reason=("仅见未读分组，同期采样未见互动面板" if event.get("panel_sample")=="closed" else
                            "仅见未读分组，未确认总数或通知明细")
                else:
                    reason=_HTTP_ISSUES[schema]
            elif event.get("http_observation")=="list_preview":
                owner,observed,count=event.get("account_id"),event.get("observed_at"),event.get("rows_count")
                # A shape sample alone is inconclusive. Only a matching
                # successful parser result can rule out a wholly unread list.
                if (platform_id=="douyin" and event.get("category")=="notifications" and code==200
                        and event.get("observation_origin")=="current_observation" and level=="INFO"
                        and type(owner) is int and type(count) is int and count>0
                        and type(observed) is int and 0<observed<4102444800 and
                        any(0<verified_lists.get((owner,time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(t))),0)<=count
                            for t in (observed,observed+1))):
                    continue
                reason="仅观察到通知列表结构，未识别通知正文"
            elif isinstance(schema,str):
                reason=_HTTP_ISSUES.get(schema)
        elif task=="work_sync" and platform_id=="xhs" and (traffic_reason:=traffic_issue(event)):
            reason=traffic_reason
        elif level=="ERROR" or event.get("stage") in ("failed","unavailable") or (isinstance(event.get("state"),str) and event["state"] in _NEGATIVE):
            for key in ("failure_code","defer_reason","state","exit_reason"):
                value=event.get(key)
                if isinstance(value,str) and value in _REASONS:
                    reason=_REASONS[value]
                    break
            reason=reason or "其他异常（原因未分类）"
        elif isinstance(event.get("defer_reason"),str) and event["defer_reason"] in ("auth_required","proxy_unavailable"):
            reason=_REASONS[event["defer_reason"]]
        if reason is None:
            continue
        observed=event.get("observed_at",event.get("last_response"))
        account=event.get("account_id")
        if task=="interaction_collect" and type(observed) is int and 0<observed<4102444800 and type(account) is int:
            # Also deduplicate legacy logs that did not label startup replays.
            scope=event.get("category") if native else page
            key=(platform,account,native,scope if isinstance(scope,str) else "",reason,observed)
            if key in seen_observations:
                continue
            seen_observations.add(key)
            stamp=time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(observed))
        incident=event.get("incident")
        if isinstance(incident,str) and re.fullmatch(r"[0-9a-f]{12}",incident):
            if incident in seen_incidents:
                continue
            seen_incidents.add(incident)
        key=(platform,area,reason)
        entry=groups.setdefault(key,{"platform":platform,"area":area,"reason":reason,
                                      "count":0,"first":stamp,"last":stamp})
        entry["count"]+=1
        entry["first"]=min(entry["first"],stamp)
        entry["last"]=max(entry["last"],stamp)
    issues=sorted(groups.values(),key=lambda row:(row["last"],row["count"]),reverse=True)
    return {"scanned":len(lines),"issue_groups":len(issues),"issues":issues[:max_groups]}
