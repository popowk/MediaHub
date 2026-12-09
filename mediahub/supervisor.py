"""Supervise the owned MediaHub process tree; never kill unrelated processes."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from .instance import instance_lock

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
        try:
            self.process = subprocess.Popen(
                [self.python, str(self.root/"bootstrap.py"), "--no-open"],
                cwd=self.root, stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                **kwargs)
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


def open_workbench():
    webbrowser.open(browser_address())
