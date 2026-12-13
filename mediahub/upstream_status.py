"""CreatorHub readiness and safe startup progress, without exposing raw output."""
from __future__ import annotations
import json
import http.client
import threading
import time
from urllib.request import build_opener, ProxyHandler
from .ai import NoRedirect

def probe(port):
    url=f"http://127.0.0.1:{int(port)}/health"
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open(url,timeout=2) as r:
            return r.status==200 and json.loads(r.read(4096))=={"status":"ok"}
    except (OSError,ValueError,http.client.HTTPException):
        return False

class UpstreamStatus:
    def __init__(self,port):
        self.port=port
        self.lock=threading.RLock()
        self.phase="waiting"
        self.message="正在等待 CreatorHub 后台启动"
        self.exit_code=None
        self.managed=False
        self.retry=threading.Event()
        self.exited=False
        self._probe_lock=threading.Lock()
        self._probe_at=float("-inf")
        self._probe_ready=False
        self._generation=0

    def set(self,phase,message,exit_code=None):
        with self.lock:
            self.phase,self.message,self.exit_code=phase,message,exit_code
            self._probe_at=float("-inf")
            self._generation+=1

    def output(self,line):
        # Recognize fixed startup milestones, never publish raw upstream output.
        stages=(
            ("正在创建隔离的 Python 环境","installing","正在创建 CreatorHub Python 环境"),
            ("正在更新 Python 安装工具","installing","正在更新 pip、setuptools 和 wheel"),
            ("正在安装 Python 依赖","installing","正在安装 CreatorHub Python 依赖"),
            ("正在安装 Patchright Chromium","installing","正在下载 Patchright Chromium 浏览器"),
            ("安装完成","starting","依赖安装完成，正在启动后台"),
            ("启动中，按 Ctrl+C","starting","正在启动 CreatorHub HTTP 服务"),
            ("No matching distribution found","failed","Python 依赖没有匹配的可安装版本"),
            ("Could not find a version that satisfies","failed","Python 依赖版本无法满足"),
            ("Failed to download","failed","浏览器或依赖下载失败"),
            ("ModuleNotFoundError","failed","CreatorHub 缺少 Python 模块"),
            ("Address already in use","failed","CreatorHub 监听端口已被占用"),
            ("Application startup failed","failed","CreatorHub 应用初始化失败"),
            ("PermissionError","failed","CreatorHub 文件或目录权限不足"),
            ("CERTIFICATE_VERIFY_FAILED","failed","下载或启动时 TLS 证书验证失败"),
            ("No space left on device","failed","磁盘空间不足"),
        )
        for fragment,phase,message in stages:
            if fragment in line:
                self.set(phase,message)

    def status(self, max_age=0):
        # Concurrent asset/API requests share one short-lived readiness check.
        # Explicit operations still use a fresh probe through require().
        with self._probe_lock:
            with self.lock:
                exited=self.managed and self.exited
                cached=max_age>0 and time.monotonic()-self._probe_at<max_age
                ready=self._probe_ready
                generation=self._generation
            if exited:
                ready=False
            elif not cached:
                ready=probe(self.port)
                with self.lock:
                    if generation==self._generation:
                        self._probe_ready=ready
                        self._probe_at=time.monotonic()
        with self.lock:
            # A startup milestone or restart may invalidate a probe while
            # the network call is in flight. Do not publish its stale result.
            if generation!=self._generation:
                ready=False
            if ready and not (self.managed and self.exited):
                phase,message="ready","CreatorHub 后台已就绪"
                self.phase,self.message=phase,message
                self.exit_code=None
            elif self.phase=="ready":
                phase,message="offline","CreatorHub 后台连接中断"
            else:
                phase,message=self.phase,self.message
            return {"ready":phase=="ready" and ready,"phase":phase,"message":message,
                    "host":"127.0.0.1","port":self.port,"exit_code":self.exit_code,
                    "managed":self.managed,"can_retry":self.managed and self.exited and not self.retry.is_set()}

    def require(self):
        state=self.status()
        if not state["ready"]:
            raise UpstreamUnavailable(state)

class UpstreamUnavailable(RuntimeError):
    def __init__(self,state):
        self.state=state
        super().__init__(state["message"]+f"（127.0.0.1:{state['port']}）")
