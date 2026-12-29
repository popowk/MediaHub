"""Feishu and DingTalk custom bot destinations configured by the local operator."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import threading
import time
import uuid
from urllib.parse import urlsplit, urlencode
from datetime import datetime, timezone, timedelta
from urllib.request import Request, build_opener

from .ai import NoRedirect
from .diagnostics import ProviderError, describe, display, service_host


BEIJING=timezone(timedelta(hours=8))
PLATFORM_NAMES={"douyin":"抖音","shipinhao":"视频号","xhs":"小红书","kuaishou":"快手","tiktok":"TikTok"}

def beijing_time(value):
    if isinstance(value,(int,float)):
        dt=datetime.fromtimestamp(value,timezone.utc)
    else:
        dt=datetime.fromisoformat(value.replace("Z","+00:00"))
        if dt.tzinfo is None:
            dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")

def account_display(source,platform,account):
    # Local lookup only. Never return credentials or a raw internal ID.
    from .catalog import rows
    try:
        found=rows(source,"SELECT alias,nickname FROM douyinaccount WHERE platform=? AND CAST(id AS TEXT)=? LIMIT 1",
                   (platform,str(account)))
        if found:
            return str(found[0]["alias"] or found[0]["nickname"] or "未命名账号")[:100]
    except (OSError,sqlite3.Error,ValueError,TypeError):
        # Older/upstream databases may lack the table during initialization.
        pass
    return "未知账号"

def provider_name(target):
    return "钉钉" if target.get("provider")=="dingtalk" else "飞书"

def validate_url(url,provider="feishu"):
    p=urlsplit(url)
    if provider=="dingtalk":
        if (p.scheme!="https" or p.netloc!="oapi.dingtalk.com" or p.path!="/robot/send"
                or p.fragment or not re.fullmatch(r"access_token=[A-Za-z0-9_-]{8,256}",p.query)):
            raise ValueError("invalid DingTalk webhook URL")
    elif provider=="feishu":
        if (p.scheme!="https" or p.netloc not in {"open.feishu.cn","open.larksuite.com"}
                or p.query or p.fragment
                or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]{8,128}",p.path)):
            raise ValueError("invalid Feishu webhook URL")
    else:
        raise ValueError("invalid webhook provider")
    return url


class Notifications:
    """Secrets are memory-only; each destination is independent."""
    def __init__(self, vault=None):
        self.lock = threading.RLock()
        self.vault = vault
        self.targets = (vault.read("webhooks") or {}) if vault and vault.available else {}

    def persist(self, targets):
        if self.vault and self.vault.available:
            self.vault.write("webhooks", targets)
        self.targets = targets

    @property
    def secure_storage(self):
        return bool(self.vault and self.vault.available)

    def routes(self):
        with self.lock:
            return {name: dict(item) for name, item in self.targets.items() if item.get("dm_enabled")}

    def route_target(self, name, route_id):
        with self.lock:
            target = self.targets.get(name)
            if target and target.get("dm_enabled") and target.get("route_id") == route_id:
                return dict(target)
            return None

    def comment_routes(self):
        with self.lock:
            return {name:dict(item) for name,item in self.targets.items() if item.get("comment_enabled")}

    def comment_target(self,name,route_id):
        with self.lock:
            item=self.targets.get(name)
            return dict(item) if item and item.get("comment_enabled") and item.get("comment_route_id")==route_id else None

    def configure_comments(self,name,enabled):
        if not isinstance(name,str) or type(enabled) is not bool:
            raise ValueError("无效评论通知设置")
        with self.lock:
            if name not in self.targets:
                raise ValueError("推送目标不存在")
            targets=dict(self.targets)
            item=dict(targets[name])
            if bool(item.get("comment_enabled"))!=enabled or (enabled and not item.get("comment_route_id")):
                item.update(comment_enabled=enabled,comment_route_id=uuid.uuid4().hex,comment_enabled_at=time.time())
                targets[name]=item
                self.persist(targets)
        return self.public()

    def configure_interaction(self,name,category,enabled):
        if not isinstance(name,str) or category not in ("likes","connections") or type(enabled) is not bool:
            raise ValueError("无效互动推送设置")
        with self.lock:
            if name not in self.targets:
                raise ValueError("推送目标不存在")
            targets=dict(self.targets)
            item=dict(targets[name])
            routes=dict(item.get("interaction_routes") or {})
            if enabled and item.get("platform","") not in ("","xhs","douyin"):
                raise ValueError("当前平台不支持互动通知")
            if enabled and category not in routes:
                routes[category]={"id":uuid.uuid4().hex,"enabled_at":time.time()}
            elif not enabled:
                routes.pop(category,None)
            item["interaction_routes"]=routes
            targets[name]=item
            self.persist(targets)
        return self.public()

    def interaction_routes(self):
        with self.lock:
            return [(name,category,dict(route),item.get("platform",""),item.get("account",""))
                    for name,item in self.targets.items()
                    for category,route in (item.get("interaction_routes") or {}).items()
                    if category in ("likes","connections") and isinstance(route,dict)]

    def interaction_target(self,name,category,route_id):
        with self.lock:
            item=self.targets.get(name)
            route=(item.get("interaction_routes") or {}).get(category) if item else None
            return dict(item) if route and route.get("id")==route_id else None

    def public(self):
        with self.lock:
            return [{"name": name, "provider":item.get("provider","feishu"), "signed": bool(item["secret"]),
                     "dm_enabled": bool(item.get("dm_enabled")), "comment_enabled":bool(item.get("comment_enabled")), "platform": item.get("platform", ""),
                     "account": item.get("account", ""), "secure_storage": self.secure_storage,
                     "interaction_categories":sorted(k for k in (item.get("interaction_routes") or {}) if k in ("likes","connections"))}
                    for name, item in self.targets.items()]

    def add(self, name, url, secret="", dm_enabled=False, platform="", account="", provider="feishu"):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError("invalid destination name")
        if not isinstance(url, str) or not isinstance(secret, str) or len(secret) > 512:
            raise ValueError("invalid destination")
        name = name.strip()
        if type(dm_enabled) is not bool or platform not in ("", "douyin", "shipinhao", "xhs", "kuaishou", "tiktok") or not isinstance(account, str) or len(account) > 100:
            raise ValueError("invalid DM filter")
        validate_url(url,provider)
        with self.lock:
            if name not in self.targets and len(self.targets) >= 20:
                raise ValueError("too many destinations")
            targets = dict(self.targets)
            previous = targets.get(name, {})
            route = {"url": url, "secret": secret, "dm_enabled": dm_enabled,
                     "platform": platform, "account": account.strip()}
            if provider=="dingtalk":
                route["provider"]=provider
            same = previous.get("provider","feishu")==provider and all(previous.get(k) == route[k] for k in route)
            route["route_id"] = previous.get("route_id") if same else uuid.uuid4().hex
            route["enabled_at"] = previous.get("enabled_at") if same else int(time.time())
            if previous.get("comment_enabled"):
                same_comment=all(previous.get(k)==route.get(k) for k in ("url","secret","platform","account")) and previous.get("provider","feishu")==provider
                route.update(comment_enabled=True,
                    comment_route_id=previous.get("comment_route_id") if same_comment and previous.get("comment_route_id") else uuid.uuid4().hex,
                    comment_enabled_at=previous.get("comment_enabled_at",time.time()) if same_comment else time.time())
            if previous.get("interaction_routes") and platform in ("","douyin","xhs"):
                same_interaction=all(previous.get(k)==route.get(k) for k in ("url","secret","platform","account")) and previous.get("provider","feishu")==provider
                route["interaction_routes"]={k:(dict(v) if same_interaction else {"id":uuid.uuid4().hex,"enabled_at":time.time()})
                    for k,v in previous["interaction_routes"].items() if k in ("likes","connections")}
            targets[name] = route
            self.persist(targets)
        return self.public()

    def delete(self, name):
        with self.lock:
            if not isinstance(name, str):
                raise ValueError("invalid destination name")
            targets = dict(self.targets)
            targets.pop(name, None)
            self.persist(targets)
        return self.public()

    def bind_report_targets(self, names):
        with self.lock:
            result = {}
            for name in dict.fromkeys(names):
                item=self.targets.get(name)
                if not item or not item.get("route_id"):
                    raise ValueError("unknown destination")
                result[name]=item["route_id"]
            return result

    def send_bound(self, bindings, message):
        results=[]
        for name, route_id in bindings.items():
            with self.lock:
                target=self.targets.get(name)
                if not target or target.get("route_id")!=route_id:
                    results.append({"name":name,"status":"failed","reason":"推送目标已删除或变更，请重新配置报告计划"})
                    continue
                try:
                    deliver(target,message)
                    results.append({"name":name,"status":"sent"})
                except Exception as exc:
                    detail=describe(exc,provider_name(target),"定时报告推送",host=service_host(target["url"]))
                    results.append({"name":name,"status":"failed","reason":display(detail)})
        return results

    def send(self, names, message):
        if (not isinstance(names, list) or not names or len(names) > 20
                or not all(isinstance(x, str) for x in names)):
            raise ValueError("select destinations")
        if not isinstance(message, str) or not 1 <= len(message) <= 3000:
            raise ValueError("invalid message")
        with self.lock:
            targets = [(name, self.targets.get(name)) for name in dict.fromkeys(names)]
        if any(item is None for _, item in targets):
            raise ValueError("unknown destination")
        results = []
        for name, target in targets:
            try:
                deliver(target, message)
                results.append({"name": name, "status": "sent"})
            except Exception as exc:
                # Never return/log exception strings: they may contain webhook tokens.
                detail = describe(exc, provider_name(target), "发送通知", host=service_host(target["url"]))
                results.append({"name": name, "status": "failed", "reason": display(detail), "detail": detail})
        return results


def deliver(target, message):
    provider=target.get("provider","feishu")
    url=validate_url(target["url"],provider)
    if provider=="dingtalk":
        payload={"msgtype":"text","text":{"content":message}}
        if target["secret"]:
            stamp=str(int(time.time()*1000))
            secret=target["secret"].encode("utf-8")
            sign=base64.b64encode(hmac.new(secret,(stamp+"\n"+target["secret"]).encode("utf-8"),hashlib.sha256).digest()).decode()
            url+="&"+urlencode({"timestamp":stamp,"sign":sign})
    else:
        payload={"msg_type":"text","content":{"text":message}}
        if target["secret"]:
            timestamp=str(int(time.time()))
            key=(timestamp+"\n"+target["secret"]).encode("utf-8")
            payload.update(timestamp=timestamp,sign=base64.b64encode(hmac.new(key,b"",hashlib.sha256).digest()).decode())
    req=Request(url,data=json.dumps(payload,ensure_ascii=False).encode(),
                headers={"Content-Type":"application/json"},method="POST")
    with build_opener(NoRedirect()).open(req,timeout=10) as response:
        raw=response.read(65537)
    if len(raw)>65536:
        raise ValueError("oversized webhook response")
    data=json.loads(raw)
    code=data.get("errcode") if provider=="dingtalk" else data.get("code",data.get("StatusCode"))
    if code!=0:
        raise ProviderError(code)


def report_summary(record):
    e = record["evidence"]
    # Keep webhook summaries aggregate-only. A partial delta must never
    # look like a complete result when coverage annotations are omitted.
    lines = ["MediaHub 运营报告", "统计周期（北京时间） "+beijing_time(record["start"])+" 至 "+beijing_time(record["end"])+"（不含结束时刻）",
             f"统计账号 {e['account_count']} 个"]
    names = {"plays":"播放","reads":"阅读","impressions":"曝光","likes":"点赞",
             "comments":"评论","shares":"分享","favorites":"收藏"}
    for key, label in names.items():
        m = e["totals"][key]
        if m.get("total") and m.get("covered")==m["total"] and type(m.get("delta")) in (int,float):
            lines.append(f"{label}变化 {m['delta']:+,}")
    return "\n".join(lines)
