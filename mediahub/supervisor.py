"""Supervise the owned MediaHub process tree; never kill unrelated processes."""
from __future__ import annotations

import os
import http.client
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
from .install_update import restore as restore_code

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
        self.health = "starting"
        self.health_failures = 0
        self.next_health = 0.0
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
        self.health = "starting"
        self.health_failures = 0
        self.next_health = self.started_at + 20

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
                    if now >= self.next_health:
                        self.next_health = now + 10
                        reason = listener_health(self.process.pid)
                        previous = self.health
                        self.health = reason
                        self.health_failures = 0 if reason == "ready" else self.health_failures + 1
                        # This log is independent of the public HTTP listener and
                        # does not depend on browser, system proxies or CreatorHub.
                        if previous != reason and self.log:
                            try:
                                self.log.write((f"\nMediaHub HTTP health: pid={self.process.pid} status={reason}\n").encode("ascii"))
                                self.log.flush()
                            except OSError:
                                pass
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

    def rollback_records(self):
        return {p.parent.name for p in (self.root/"data"/"rollbacks").glob("*/journal.json")}

    def installed_record(self,before,tag):
        parent=self.root/"data"/"rollbacks"
        candidates=[]
        for ident in self.rollback_records()-before:
            if len(ident)!=32 or any(c not in "0123456789abcdef" for c in ident):
                continue
            folder=parent/ident
            if folder.is_symlink() or (folder/"journal.json").is_symlink():
                continue
            data=json.loads((folder/"journal.json").read_text(encoding="utf-8"))
            if data.get("status")=="installed" and data.get("tag")==tag:
                candidates.append(folder)
        if len(candidates)!=1:
            raise RuntimeError("cannot identify the installed update rollback record")
        return candidates[0]

    def await_runtime(self,expected_version=None,timeout=60):
        deadline=time.monotonic()+timeout
        while True:
            child=self.process
            if child is None or child.poll() is not None:
                raise RuntimeError("MediaHub exited before startup verification")
            if expected_version is None:
                # Restored legacy versions may not expose /api/runtime.
                ready=workbench_ready()
            else:
                ready=runtime_ready(child.pid,expected_version)
            if ready and child.poll() is None:
                return
            if time.monotonic()>=deadline:
                raise RuntimeError("MediaHub startup health verification timed out")
            time.sleep(.5)

    def assert_stopped(self):
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
            sock.settimeout(.5)
            if sock.connect_ex(("127.0.0.1",8001))==0:
                raise RuntimeError("service port is still occupied; maintenance aborted")

    def maintain(self, request):
        # Called from the tray's worker, serialized with start/stop/restart.
        # Recheck all file names in the child updater; never execute a supplied command.
        stopped=False
        folder=None
        marker=None
        before=set()
        action=request["action"]
        directory=self.root/"data"/"logs"
        try:
            from .maintenance_handoff import validate
            validate(action,request["target"])
            if action=="update":
                from .install_update import verify
                archive=self.root/"data"/"updates"/request["target"]
                if not archive.is_file() or archive.is_symlink():
                    raise ValueError("update archive is missing or unsafe")
                marker=verify(archive)
                before=self.rollback_records()
                command=[self.python,"-m","mediahub.install_update","install",str(archive),"--stopped"]
            else:
                command=[self.python,"-m","mediahub.backup","restore",request["target"],"--stopped"]
            self.stop()
            stopped=True
            self.assert_stopped()
            self.handoff.write_status(request,"running","服务已停止，正在校验并执行维护")
            directory.mkdir(parents=True,exist_ok=True)
            with (directory/"maintenance.log").open("ab") as log:
                subprocess.run(command,cwd=self.root,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=180)
                if action=="update":
                    folder=self.installed_record(before,marker["tag"])
                    subprocess.run([self.python,str(self.root/"launch.py"),"--setup-only"],
                                   cwd=self.root,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=300)
            self.handoff.write_status(request,"restarting","维护完成，正在检查新服务是否正常")
            self.start()
            self.await_runtime(marker["tag"].lstrip("v") if marker else None)
            self.handoff.write_status(request,"completed","维护完成，MediaHub 网页服务已通过启动检测；CreatorHub 独立启动")
        except Exception as exc:
            reason=display(describe(exc,"系统维护","执行维护任务"))
            if folder is not None:
                # Roll back only the exact successfully installed code revision.
                # Never automatically restore databases or notification state.
                self.handoff.write_status(request,"restarting","更新后启动或依赖检查失败，正在回滚旧代码")
                try:
                    self.stop()
                    self.assert_stopped()
                    with instance_lock(self.root/"data"):
                        restore_code(self.root,folder)
                    with (directory/"maintenance.log").open("ab") as log:
                        subprocess.run([self.python,str(self.root/"launch.py"),"--setup-only"],
                                       cwd=self.root,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=300)
                    self.start()
                    self.await_runtime()
                    self.handoff.write_status(request,"failed",reason+"；已回滚旧代码，旧版网页服务已恢复")
                    return
                except Exception as rollback_exc:
                    reason+="；自动恢复失败："+display(describe(rollback_exc,"系统维护","更新回滚"))
                    try:
                        self.stop()
                    except Exception:
                        pass
            self.handoff.write_status(request,"failed",reason+("；请查看维护日志并手动启动" if stopped else "；请检查更新或查看维护日志"))
            if stopped:
                # Do not leave a failed maintenance launch running or schedule a
                # crash restart until the operator has inspected it.
                try:
                    self.stop()
                except Exception:
                    pass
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
                    "last_exit":self.last_exit,"failures":self.failures,
                    "health":self.health if running else "stopped","health_failures":self.health_failures if running else 0}


def browser_address():
    return "http://127.0.0.1:8001"


def listener_health(pid):
    # Direct loopback socket; never route through a system/browser proxy.
    connection = http.client.HTTPConnection("127.0.0.1", 8001, timeout=2)
    try:
        connection.request("GET", "/api/runtime", headers={"Connection":"close"})
        response = connection.getresponse()
        if response.status != 200:
            return "http_" + str(response.status)
        data = json.loads(response.read(4096))
        if not isinstance(data,dict) or data.get("service") != "MediaHub":
            return "unexpected_service"
        return "ready" if data.get("pid") == pid else "process_mismatch"
    except http.client.RemoteDisconnected:
        return "empty_response"
    except TimeoutError:
        return "timeout"
    except ConnectionRefusedError:
        return "refused"
    except ConnectionResetError:
        return "connection_reset"
    except (http.client.HTTPException, ValueError):
        return "protocol_error"
    except OSError:
        return "network_error"
    finally:
        connection.close()


def workbench_ready():
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(
                browser_address()+"/health", timeout=1) as response:
            return response.status==200 and json.loads(response.read(4096))=={
                "service":"MediaHub","status":"ok"}
    except (OSError, ValueError):
        return False


def runtime_ready(pid,version):
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open(
                browser_address()+"/api/runtime",timeout=1) as response:
            data=json.loads(response.read(4096))
            return response.status==200 and data=={"service":"MediaHub","pid":pid,"version":version}
    except (OSError,ValueError):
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

