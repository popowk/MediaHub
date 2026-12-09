"""Multiple Feishu custom bot destinations, configured by the local operator."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
import time
import uuid
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .ai import NoRedirect
from .diagnostics import ProviderError, describe, display, service_host


def validate_url(url):
    p = urlsplit(url)
    if (p.scheme != "https" or p.netloc not in {"open.feishu.cn", "open.larksuite.com"}
            or p.query or p.fragment
            or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]{8,128}", p.path)):
        raise ValueError("invalid Feishu webhook URL")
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

    def public(self):
        with self.lock:
            return [{"name": name, "signed": bool(item["secret"]),
                     "dm_enabled": bool(item.get("dm_enabled")), "platform": item.get("platform", ""),
                     "account": item.get("account", ""), "secure_storage": self.secure_storage}
                    for name, item in self.targets.items()]

    def add(self, name, url, secret="", dm_enabled=False, platform="", account=""):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError("invalid destination name")
        if not isinstance(url, str) or not isinstance(secret, str) or len(secret) > 512:
            raise ValueError("invalid destination")
        name = name.strip()
        if type(dm_enabled) is not bool or platform not in ("", "douyin", "shipinhao", "xhs", "kuaishou", "tiktok") or not isinstance(account, str) or len(account) > 100:
            raise ValueError("invalid DM filter")
        validate_url(url)
        with self.lock:
            if name not in self.targets and len(self.targets) >= 20:
                raise ValueError("too many destinations")
            targets = dict(self.targets)
            previous = targets.get(name, {})
            route = {"url": url, "secret": secret, "dm_enabled": dm_enabled,
                     "platform": platform, "account": account.strip()}
            same = all(previous.get(k) == route[k] for k in route)
            route["route_id"] = previous.get("route_id") if same else uuid.uuid4().hex
            route["enabled_at"] = previous.get("enabled_at") if same else int(time.time())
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
                    detail=describe(exc,"飞书","定时报告推送",host=service_host(target["url"]))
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
                detail = describe(exc, "飞书", "发送通知", host=service_host(target["url"]))
                results.append({"name": name, "status": "failed", "reason": display(detail), "detail": detail})
        return results


def deliver(target, message):
    payload = {"msg_type": "text", "content": {"text": message}}
    if target["secret"]:
        timestamp = str(int(time.time()))
        key = (timestamp + "\n" + target["secret"]).encode("utf-8")
        payload.update(timestamp=timestamp,
                       sign=base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode())
    req = Request(validate_url(target["url"]), data=json.dumps(payload, ensure_ascii=False).encode(),
                  headers={"Content-Type":"application/json"}, method="POST")
    with build_opener(NoRedirect()).open(req, timeout=10) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("oversized webhook response")
    data = json.loads(raw)
    if data.get("code", data.get("StatusCode")) != 0:
        raise ProviderError(data.get("code", data.get("StatusCode")))


def report_summary(record):
    e = record["evidence"]
    lines = ["MediaHub 运营报告", "区间（UTC）："+record["start"]+" — "+record["end"],
             "账号数："+str(e["account_count"]), "作品数："+str(e["work_count"])]
    names = {"plays":"播放","reads":"阅读","impressions":"曝光","likes":"点赞",
             "comments":"评论","shares":"分享","favorites":"收藏"}
    for key, label in names.items():
        m = e["totals"][key]
        lines.append(f"{label}变化：{m['delta'] if m['delta'] is not None else '未知'}（覆盖 {m['covered']}/{m['total']}）")
    lines.append("仅统计有可比较快照的作品；非全量。")
    return "\n".join(lines)
