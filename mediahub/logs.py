"""Bounded, searchable local diagnostics; no arbitrary file access."""
from __future__ import annotations

from pathlib import Path
import re
import json
import time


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
                if mode == "normal" and re.search(r" (?:INFO|WARNING|ERROR) detail ",line):
                    continue
                if task:
                    marker=line.find(" INFO detail ")
                    if marker>=0:
                        try:
                            event=json.loads(line[marker+13:])
                        except (ValueError,TypeError):
                            continue
                        if not isinstance(event,dict) or event.get("task")!=task:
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
_LAUNCH_ISSUES={"local_required":"当前不是本机访问","logged_out":"通知页账号未登录","verification":"通知页要求平台验证",
                "unconfirmed":"通知页打开结果未确认","invalid_request":"打开通知页的前置条件未满足",
                "upstream_unavailable":"账号浏览器服务不可用","launch_failed":"打开通知页失败"}
_REASONS={"auth_required":"需要登录","login_required":"需要登录","verification_required":"需要平台验证",
          "rate_limited":"触发限流","timeout":"请求超时","network_error":"网络异常","browser_error":"浏览器异常",
          "invalid_response":"返回格式异常","upstream_error":"上游错误","unsupported":"不支持",
          "proxy_unavailable":"代理不可用","missing_identity":"缺少账号身份","not_captured":"未采集到结果","empty_feed":"未返回作品或列表数据"}
_NEGATIVE={"failed","error","unavailable","uncertain","login_required","verification_required",
           "rate_limited","invalid_response","upstream_error","not_captured"}


def log_issue_summary(lines, max_groups=20):
    """Summarize the selected lines, never return bodies or arbitrary fields."""
    groups={}
    seen_incidents=set()

    def ranked(line):
        match=_ISSUE_LINE.match(line)
        if not match:
            return False
        return match.group(2) == "ERROR" and match.group(3).startswith("failure ")

    # A structured failure and its corresponding task can report the same incident.
    for line in sorted(lines,key=ranked,reverse=True):
        match=_ISSUE_LINE.match(line)
        if not match:
            continue
        stamp,level,rest=match.groups()
        structured=rest.startswith(("detail ","failure "))
        failure=rest.startswith("failure ")
        event={}
        if structured:
            try:
                raw=json.loads(rest.split(" ",1)[1])
                event=raw if isinstance(raw,dict) else {}
            except (ValueError,RecursionError):
                pass
        platform_id=event.get("platform")
        platform=_PLATFORMS.get(platform_id,"—") if isinstance(platform_id,str) else "—"
        task=event.get("task")
        operation=event.get("operation")
        area=(_TASKS.get(task) if isinstance(task,str) else None) or (_OPERATIONS.get(operation) if isinstance(operation,str) else None) or "其他环节"
        reason=None
        page=event.get("page_state")
        launch=event.get("interaction_open")
        code=event.get("http_status")
        if task=="interaction_collect" and isinstance(launch,str) and launch in _LAUNCH_ISSUES:
            reason=_LAUNCH_ISSUES[launch]
        elif task=="interaction_collect" and isinstance(page,str) and page in _PAGE_ISSUES:
            reason=_PAGE_ISSUES[page]
        elif type(code) is int and 400<=code<=599 and (failure or structured):
            reason="HTTP "+str(code)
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
