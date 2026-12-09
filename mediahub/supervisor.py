"""Supervise the owned MediaHub process tree; never kill unrelated processes."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
import json
from urllib.request import build_opener, ProxyHandler
from .ai import NoRedirect
from .instance import instance_lock
from .maintenance_handoff import Handoff, TOKEN_ENV
from .diagnostics import describe, display

ROOT = Path(__file__).resolve().parents[1]


class Supervisor:
    def __init__(self, root=ROOT, python=None, restart_limit=3):
        self.root = Path(root)
        self.python = str(python or sys.executable)
        self.restart_limit = restart_limit
        self.lock = threading.RLock()
        self.process = None
        self.wanted = False
        self.failures = 0
        self.started_at = 0.0
        self.last_exit = None
        self.retry_at = 0.0
        self.log = None
        self.token = ""
        self.handoff = Handoff(self.root / "data")

    def start(self):
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                return False
            # Do not launch over an independently running workbench.
            with instance_lock(self.root / "data"):
                pass
            self.wanted = True
            self.failures = 0
            self.retry_at = 0.0
            self._spawn()
            return True

    def _spawn(self):
        directory = self.root / "data" / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "launcher.log"
        if path.exists() and path.stat().st_size > 2*1024*1024:
            path.replace(directory / "launcher.log.1")
        self.log = path.open("ab")
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.token = secrets.token_hex(32)
        env = dict(os.environ, **{TOKEN_ENV: self.token})
        try:
            self.process = subprocess.Popen(
                [self.python, str(self.root/"bootstrap.py"), "--no-open"],
                cwd=self.root, stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                env=env, **kwargs)
        except BaseException:
            self.log.close()
            self.log = None
            self.wanted = False
            raise
        self.started_at = time.monotonic()

    def _close_log(self):
        if self.log:
            self.log.close()
            self.log = None

    def tick(self):
        with self.lock:
            now = time.monotonic()
            if self.process is not None and self.process.poll() is None and self.token:
                request = self.handoff.take(self.token)
                if request is not None:
                    self.maintain(request)
                    return
            if self.process is not None:
                code = self.process.poll()
                if code is None:
                    return
                self.last_exit = code
                self.process = None
                self._close_log()
                if not self.wanted or code == 0:
                    self.wanted = False
                    return
                if now-self.started_at >= 300:
                    self.failures = 0
                self.failures += 1
                self.retry_at = now + min(60, 5*2**(self.failures-1))
            if self.wanted and self.failures <= self.restart_limit and now >= self.retry_at:
                try:
                    with instance_lock(self.root / "data"):
                        pass
                except RuntimeError:
                    self.wanted = False
                    return
                self._spawn()
            elif self.failures > self.restart_limit:
                self.wanted = False

    def maintain(self, request):
        # Called from the tray's worker, serialized with start/stop/restart.
        # Recheck all file names in the child updater; never execute a supplied command.
        stopped = False
        try:
            if request["action"]=="update":
                # An older staged release may have been deleted by release retention.
                # Check before stopping the usable service; installer rechecks on apply.
                from .maintenance_handoff import validate
                from .install_update import verify
                validate("update",request["target"])
                archive=self.root/"data"/"updates"/request["target"]
                if not archive.is_file() or archive.is_symlink():
                    raise ValueError("update archive is missing or unsafe")
                verify(archive)
            self.stop()
            stopped = True
            for port in (8000,8001):
                with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
                    sock.settimeout(0.5)
                    if sock.connect_ex(("127.0.0.1",port)) == 0:
                        raise RuntimeError("service port is still occupied; maintenance aborted")
            action = request["action"]
            target = request["target"]
            from .maintenance_handoff import validate
            validate(action,target)
            if action=="update":
                archive = self.root/"data"/"updates"/target
                if not archive.is_file() or archive.is_symlink():
                    raise ValueError("update archive is missing or unsafe")
                command = [self.python,"-m","mediahub.install_update","install",str(archive),"--stopped"]
            else:
                command = [self.python,"-m","mediahub.backup","restore",target,"--stopped"]
            self.handoff.write_status(request,"running","服务已停止，正在校验并执行维护")
            directory = self.root/"data"/"logs"
            directory.mkdir(parents=True,exist_ok=True)
            with (directory/"maintenance.log").open("ab") as log:
                subprocess.run(command,cwd=self.root,stdout=log,stderr=subprocess.STDOUT,check=True)
                if action=="update":
                    subprocess.run([self.python,str(self.root/"launch.py"),"--setup-only"],
                                   cwd=self.root,stdout=log,stderr=subprocess.STDOUT,check=True)
            self.handoff.write_status(request,"restarting","维护成功，正在启动服务")
            self.start()
            self.handoff.write_status(request,"completed","维护完成，已请求启动服务；请刷新网页确认")
        except Exception as exc:
            reason=display(describe(exc,"系统维护","执行维护任务"))
            # An incomplete install/restore requires operator inspection; do not
            # blindly run possibly inconsistent code or data.
            self.handoff.write_status(request,"failed",reason+("；请查看维护日志并手动启动" if stopped else "；服务未停止，请重新检查更新或查看维护日志"))
            if stopped:
                self.wanted=False

    def stop(self):
        with self.lock:
            self.wanted = False
            child = self.process
            if child is None:
                self._close_log()
                return
            if child.poll() is None:
                try:
                    if os.name == "nt":
                        child.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        os.killpg(child.pid, signal.SIGINT)
                    child.wait(timeout=20)
                except (OSError, subprocess.TimeoutExpired):
                    if child.poll() is None:
                        if os.name == "nt":
                            subprocess.run(["taskkill","/PID",str(child.pid),"/T","/F"],
                                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                           timeout=15,check=False)
                        else:
                            os.killpg(child.pid, signal.SIGKILL)
                        child.wait(timeout=15)
            self.last_exit = child.poll()
            self.process = None
            self._close_log()

    def restart(self):
        with self.lock:
            self.stop()
            return self.start()

    def status(self):
        with self.lock:
            running = self.process is not None and self.process.poll() is None
            return {"running":running,"wanted":self.wanted,
                    "pid":self.process.pid if running else None,
                    "last_exit":self.last_exit,"failures":self.failures}


def browser_address():
    from .access import Access
    return Access.from_env().origin(8001)


def workbench_ready():
    from .access import Access
    access = Access.from_env()
    if access.lan:
        # The browser handles HTTPS certificate trust and authentication.
        try:
            with socket.create_connection((access.host, 8001), timeout=0.5):
                return True
        except OSError:
            return False
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(
                access.origin(8001)+"/health", timeout=1) as response:
            return response.status==200 and json.loads(response.read(4096))=={
                "service":"MediaHub","status":"ok"}
    except (OSError, ValueError):
        return False


def open_workbench(timeout=15):
    deadline = time.monotonic()+timeout
    while True:
        if workbench_ready():
            webbrowser.open(browser_address())
            return
        if time.monotonic()>=deadline:
            raise RuntimeError("MediaHub workbench is not ready")
        time.sleep(0.25)

