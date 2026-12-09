"""Local, view-triggered Douyin inbox synchronization.

Only existing active own accounts and the upstream read/sync API are used.
No sending, automatic replies, login changes, or risk-control overrides.
"""
from __future__ import annotations

import http.client
import json
import threading
import time

from . import catalog
from .native_gateway import dm_sync_result
from .diagnostics import record


class InboxSync:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.results = {}
        self.next_due = {}
        self.state = "idle"

    def public(self):
        with self.lock:
            return {"state": self.state, "running": self.running,
                    "accounts": list(self.results.values())}

    def start(self, wb):
        with self.lock:
            if self.running:
                return False
            if wb.stop_event.is_set():
                return False
            self.running = True
            self.state = "checking"
        try:
            threading.Thread(target=self.run, args=(wb,), daemon=True).start()
        except (OSError, RuntimeError):
            with self.lock:
                self.running = False
                self.state = "worker_error"
            raise
        return True

    def run(self, wb):
        state = "finished"
        try:
            if not wb.upstream_status.status(max_age=2)["ready"]:
                state = "unavailable"
                return
            accounts = [a for a in catalog.accounts(wb.source, "douyin")
                        if a["status"] == "active" and type(a["id"]) is int and a["id"] > 0]
            if not accounts:
                state = "no_active_accounts"
                return
            with self.lock:
                ids = {a["id"] for a in accounts}
                self.results = {k:v for k,v in self.results.items() if k in ids}
                self.next_due = {k:v for k,v in self.next_due.items() if k in ids}
                due = [a for a in accounts if self.next_due.get(a["id"], 0) <= time.monotonic()][:15]
            for a in due:
                if wb.stop_event.is_set():
                    state = "stopped"
                    break
                ident = a["id"]
                with self.lock:
                    # Never immediately retry ambiguous or risk-deferred requests.
                    self.next_due[ident] = time.monotonic() + 900
                    self.results[ident] = {"account_id": ident, "state": "syncing"}
                    self.state = "syncing"
                conn = http.client.HTTPConnection("127.0.0.1", wb.upstream_port, timeout=120)
                try:
                    conn.request("POST", f"/api/accounts/{ident}/dm/sync",
                                 headers={"Accept":"application/json", "Connection":"close",
                                          "Origin":f"http://127.0.0.1:{wb.upstream_port}"})
                    response = conn.getresponse()
                    raw = response.read(16385)
                    result = (dm_sync_result(response.status,raw) if len(raw)<=16384
                              else {"state":"invalid_response","http_status":response.status})
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    result = {"state":"uncertain","error":type(exc).__name__}
                    record(wb.logger,exc,"CreatorHub","聚合私信同步",platform="douyin",account=str(ident))
                finally:
                    conn.close()
                with self.lock:
                    self.results[ident] = {"account_id":ident, **result}
                    self.next_due[ident] = time.monotonic() + 900
                wb.logger.info("CreatorHub inbox sync %s",json.dumps({"account_id":ident,**result},ensure_ascii=False))
        except Exception as exc:
            state = "error"
            record(wb.logger,exc,"CreatorHub","聚合私信检查")
        finally:
            with self.lock:
                self.state = state
                self.running = False
