"""Loopback-only analytics workbench; upstream remains a separate local service."""
from __future__ import annotations

import argparse
import re
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import logging
import sqlite3
import socket
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from .ai import generate, has_report_metrics
from . import catalog, inbox
from .upstream_status import UpstreamStatus, UpstreamUnavailable
from .instance import instance_lock
from .backup import backup, list_backups, BackupSchedule, cleanup_backups
from .maintenance_handoff import Handoff, TOKEN_ENV
from .updates import release, stage as stage_update, current_version, UpdatePreferences
from .diagnostics import record as log_error, display as error_text, service_host, task_detail
from .access import Access
from .network import NetworkSettings, network_servers, local_interfaces
from .lan_session import Sessions
from .logs import Logs, page_limit, LOG_PAGE_MAX, log_issue_summary
from .vault import Vault
from .dm_queue import DMQueue, MERGE_SECONDS
from .channels_login_alerts import ChannelLoginAlerts
from .inbox_sync import InboxSync
from .comment_inbox import CommentInbox
from .comment_notifications import CommentNotifications
from .inbox_realtime import InboxRealtime, xhs_realtime_status, configure_xhs_realtime
from .history import History, markdown_bytes
from .exports import xlsx_bytes, docx_bytes, printable_html
from .settings import ModelSettings
from .shared_ai import SharedAI,bridge_request
from .native_gateway import native_request, safe_route
from .transport_diagnostics import TransportDiagnostics
from .workbench_page import render_page
from .schedules import Schedules
from .account_sync import AccountSync
from .native_progress import NativeProgress
from .alerts import Alerts
from .work_labels import WorkLabels
from .notifications import Notifications, report_summary
from .metrics import Store
from .report import build_comparison, export_csv
from .followers import follower_report
from .upstream import sync, DEFAULT_DB, DEFAULT_STORE

PAGE = Path(__file__).with_name("workbench.html")
# Full pages carry up to 200 exact comment identities or 100 interaction identities.
BATCH_JSON_LIMITS = {
    "/api/comment-inbox/handle-page": 1024 * 1024,
    "/api/interaction-inbox/mark-batch": 256 * 1024,
}


class Workbench:
    def __init__(self, source: Path, destination: Path, upstream_port: int, interval: int = 900):
        self.source, self.destination = source, destination
        self.upstream_port = upstream_port
        import secrets
        self.exact_reply_token=secrets.token_hex(32)
        self.upstream_status = UpstreamStatus(upstream_port)
        self.interval = interval
        self.store = Store(destination)
        self.snapshot_cache = {}
        self.work_labels = WorkLabels(self.store)
        self.account_order = catalog.AccountOrder(self.store)
        self.lock = threading.Lock()
        self.ai_lock = threading.Lock()
        self.ai_progress_lock = threading.Lock()
        self.ai_progress = None
        self.maintenance_lock = threading.Lock()
        self.last_update = None
        self.update_preferences = UpdatePreferences(destination.parent)
        self.backup_schedule = BackupSchedule(destination.parent)
        self.handoff = Handoff(destination.parent)
        self.supervisor_token = os.getenv(TOKEN_ENV, "")
        self.login_lock = threading.Lock()
        self.login_tasks = {}
        self.vault = Vault(destination.parent)
        self.settings = ModelSettings(destination.parent / "model.json", self.vault)
        self.network = NetworkSettings(destination.parent)
        self.shared_ai = SharedAI(self)
        self.history = History(destination.parent / "reports.sqlite")
        self.notifications = Notifications(self.vault)
        self.dm_queue = DMQueue(destination.parent / "notifications.sqlite")
        self.channels_login_alerts = ChannelLoginAlerts(destination.parent / "notifications.sqlite")
        self.inbox_sync = InboxSync(destination.parent / "notifications.sqlite")
        self.comment_inbox = CommentInbox(destination.parent / "notifications.sqlite")
        from .interaction_probe import InteractionProbe
        self.interaction_probe=InteractionProbe(destination.parent / "notifications.sqlite")
        from .xhs_auto_notifications import XHSAuto,DouyinAuto
        self.xhs_auto=XHSAuto()
        self.douyin_auto=DouyinAuto()
        self.xhs_auto_token=None
        self.comment_notifications = CommentNotifications(destination.parent / "notifications.sqlite")
        self.notify_scan_wake = threading.Event()
        self.notify_scan_status = {"last_ok":None,"error":False}
        self.inbox_realtime = InboxRealtime(destination.parent / "notifications.sqlite",
                                            on_message=self.notify_scan_wake.set,
                                            notification_routes=self.notifications.routes)
        self.schedules = Schedules(destination.parent / "notifications.sqlite")
        self.account_sync = AccountSync(destination.parent / "notifications.sqlite",source=source,port=upstream_port)
        self.native_progress = NativeProgress()
        self.alerts = Alerts(destination.parent / "notifications.sqlite")
        self.notify_lock = threading.Lock()
        self.notify_wake = threading.Event()
        self.comment_notify_wake = threading.Event()
        self.interaction_notify_wake = threading.Event()
        self.stop_event = threading.Event()
        self.state = {"status": "waiting", "time": None}
        self.logger = logging.getLogger("mediahub.workbench")
        self.logger.setLevel(logging.INFO)
        log_path = destination.parent / "logs"
        log_path.mkdir(parents=True, exist_ok=True)
        self.logs = Logs(log_path)
        if not self.logger.handlers:
            handler = RotatingFileHandler(log_path / "workbench.log", maxBytes=1048576,
                                          backupCount=20, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self.logger.addHandler(handler)
        from .diagnostics import runtime_detail
        runtime_detail(self.logger,version=current_version())
        self.worker = threading.Thread(target=self.loop, daemon=True)
        self.inbox_worker = threading.Thread(target=self.inbox_loop, daemon=True)
        self.xhs_auto_worker=threading.Thread(target=self.xhs_auto_loop,daemon=True,name="native-interactions")
        self.report_worker = threading.Thread(target=self.report_loop, daemon=True)
        self.notify_worker = threading.Thread(target=self.notification_loop, daemon=True)
        self.comment_notify_worker = threading.Thread(target=self.comment_notification_loop,daemon=True,name="comment-webhook")
        self.interaction_notify_worker = threading.Thread(target=self.interaction_notification_loop,daemon=True,name="interaction-webhook")
        self.notify_scan_worker = threading.Thread(target=self.notification_scan_loop, daemon=True)

    def start_workers(self):
        """Start every background service for both desktop and standalone entrypoints."""
        for worker in (self.worker,self.inbox_worker,self.xhs_auto_worker,self.report_worker,self.notify_scan_worker,self.notify_worker,self.comment_notify_worker,self.interaction_notify_worker):
            worker.start()

    def stop_workers(self):
        """Signal all workers and release realtime connections before upstream exits."""
        self.stop_event.set()
        self.account_sync.progress_wake.set()
        self.notify_wake.set()
        self.notify_scan_wake.set()
        self.comment_notify_wake.set()
        self.interaction_notify_wake.set()
        self.inbox_realtime.shutdown()

    def join_workers(self):
        for worker in (self.worker,self.inbox_worker,self.xhs_auto_worker,self.report_worker,self.notify_scan_worker,self.notify_worker,self.comment_notify_worker,self.interaction_notify_worker):
            worker.join(timeout=3)

    def refresh(self):
        if not self.lock.acquire(blocking=False):
            return {"status": "busy"}
        try:
            stamp = datetime.now(timezone.utc).isoformat()
            if not self.source.is_file():
                self.state = {"status": "waiting", "time": stamp, "message": "请先在 CreatorHub 登录并同步自己的作品"}
            else:
                result = sync(self.source, self.destination, cache=self.snapshot_cache)
                self.state = {"status": "ok", "time": stamp, **result}
                self.logger.info("sync processed=%d skipped=%d reused=%d", result["processed"], result["skipped"],result["reused"])
        except Exception as exc:
            detail = log_error(self.logger, exc, "SQLite", "同步作品快照", stage="上游数据库读取及写入")
            self.state = {"status": "error", "time": datetime.now(timezone.utc).isoformat(),
                          "incident": detail["incident"], "message": error_text(detail), "detail": detail}
        finally:
            self.lock.release()
        return dict(self.state)

    def xhs_auto_loop(self):
        while not self.stop_event.is_set():
            for reader,label in ((self.xhs_auto,"小红书"),(self.douyin_auto,"抖音")):
                if self.stop_event.is_set():
                    return
                try:
                    reader.tick(self)
                except Exception as exc:
                    log_error(self.logger,exc,"CreatorHub",label+"自动互动读取")
            self.stop_event.wait(10)

    def report_loop(self):
        while not self.stop_event.is_set():
            try:
                self.schedules.tick(self)
                from .report_insights import resume_recent
                resume_recent(self)
            except Exception as exc:
                log_error(self.logger, exc, "自动运营报告", "计划任务调度")
            self.stop_event.wait(30)

    def inbox_loop(self):
        # Local scheduling must not wait behind backup, work snapshots or
        # shared-model synchronization. InboxSync still owns its 30-second
        # admission tick and persistent platform cooldowns; InboxRealtime
        # retains its native connection cap and renewal/backoff policy.
        while not self.stop_event.is_set():
            try:
                self.inbox_realtime.tick(self)
            except Exception as exc:
                detail=log_error(self.logger,exc,"CreatorHub","私信实时监听")
                task_detail(self.logger,"dm_realtime","failed",incident=detail.get("incident"),state="uncertain")
            try:
                self.inbox_sync.tick(self)
            except Exception as exc:
                detail=log_error(self.logger,exc,"CreatorHub","定时私信同步")
                task_detail(self.logger,"dm_collect","failed",incident=detail.get("incident"),state="uncertain")
            events_changed=False
            try:
                if self.interaction_probe.tick(self.logger) is True:
                    events_changed=True
                    self.comment_notify_wake.set()
                    self.interaction_notify_wake.set()
            except Exception as exc:
                log_error(self.logger,exc,"CreatorHub","互动通知响应诊断")
            try:
                self.comment_inbox.tick(self,events_changed=events_changed)
            except Exception as exc:
                detail=log_error(self.logger,exc,"CreatorHub","作品评论接收")
                task_detail(self.logger,"comment_collect","failed",incident=detail.get("incident"),state="failed")
            self.stop_event.wait(5)

    def loop(self):
        next_sync = 0.0
        next_prune = 0.0
        next_backup_check = 0.0
        from .runtime_health import INTERVAL,log_sample
        started=time.monotonic()
        next_health=started+INTERVAL
        while not self.stop_event.is_set():
            if time.monotonic()>=next_health:
                next_health=time.monotonic()+INTERVAL
                try:
                    log_sample(self,started)
                except Exception as exc:
                    log_error(self.logger,exc,"系统维护","运行健康采样")
            try:
                self.shared_ai.tick()
            except Exception as exc:
                log_error(self.logger,exc,"CreatorHub","共享模型同步")
            try:
                # Both observers consume the same unfiltered native task snapshot on a busy tick.
                self.account_sync.tick(self,on_snapshot=lambda rows:self.native_progress.tick(self,rows=rows))
            except Exception as exc:
                detail=log_error(self.logger,exc,"CreatorHub","定时作品同步")
                task_detail(self.logger,"work_sync","failed",incident=detail.get("incident"),state="uncertain")
            try:
                self.native_progress.tick(self)
            except Exception as exc:
                log_error(self.logger,exc,"CreatorHub","后台活动任务日志")
            if time.monotonic() >= next_prune:
                try:
                    self.logs.prune()
                except Exception as exc:
                    log_error(self.logger,exc,"系统维护","清理过期日志")
                next_prune = time.monotonic() + 86400
            if time.monotonic() >= next_backup_check and self.maintenance_lock.acquire(blocking=False):
                try:
                    pending=self.handoff.status() or {}
                    protected=pending.get("target") if pending.get("action")=="restore" and pending.get("state") in ("queued","running","restarting") else None
                    saved = self.backup_schedule.tick(protected=protected)
                    if saved:
                        self.logger.info("automatic backup completed id=%s",saved["id"])
                    next_backup_check = time.monotonic()+300
                except Exception as exc:
                    log_error(self.logger,exc,"系统维护","定时备份")
                    next_backup_check = time.monotonic()+300
                finally:
                    self.maintenance_lock.release()
            if time.monotonic() >= next_sync:
                self.refresh()
                next_sync = time.monotonic() + self.interval
            try:
                self.account_sync.wait_for_progress(self,min(30,self.interval))
            except Exception as exc:
                log_error(self.logger,exc,"CreatorHub","读取本机作品同步进度")
                self.stop_event.wait(min(30,self.interval))

    def notification_scan_loop(self):
        # Keep scanning local committed messages even if a webhook is slow.
        # No browser or platform polling is performed by this worker.
        # Native XHS writes are detected by the existing DB/WAL signature;
        # Douyin SSE also wakes us early. Idle scans skip SQL.
        while not self.stop_event.is_set():
            self.notify_scan_wake.clear()
            try:
                scan_started=time.monotonic()
                added=self.dm_queue.scan(self.source,self.notifications,skip_unchanged=True,merge_window=MERGE_SECONDS)
                self.notify_scan_status={"last_ok":int(time.time()),"error":False}
                if added:
                    task_detail(self.logger,"dm_queue_scan","finished",state="collected",
                                queued=added,elapsed_ms=round((time.monotonic()-scan_started)*1000))
                if added:
                    self.logger.info("dm queued=%d",added)
                    self.notify_wake.set()
            except Exception as exc:
                self.notify_scan_status={**self.notify_scan_status,"error":True}
                detail=log_error(self.logger,exc,"私信通知","扫描通知队列",stage="后台任务")
                task_detail(self.logger,"dm_queue_scan","failed",incident=detail.get("incident"),state="uncertain")
            # Bound bursts to four scans/second. An event arriving during a
            # scan is retained until the next pass. Otherwise check local
            # file changes every second, including with the browser closed.
            if self.stop_event.wait(0.25):
                break
            self.notify_scan_wake.wait(0.75)

    def comment_notification_loop(self):
        self._event_delivery_loop(self.comment_notify_wake,self.comment_notifications.tick,
                                  "作品评论","评论通知检查","comment_delivery")

    def interaction_notification_loop(self):
        self._event_delivery_loop(self.interaction_notify_wake,self.interaction_probe.deliver_optional,
                                  "互动通知","互动通知发送检查","interaction_delivery")

    def _event_delivery_loop(self,wake,deliver_batch,component,operation,task):
        """Separate wake events and bounded batches keep slow sends isolated."""
        while not self.stop_event.is_set():
            wake.clear()
            started=time.monotonic()
            exhausted=False
            try:
                exhausted=deliver_batch(self) is True
            except Exception as exc:
                detail=log_error(self.logger,exc,component,operation)
                task_detail(self.logger,task,"failed",incident=detail.get("incident"),state="uncertain",
                            elapsed_ms=round((time.monotonic()-started)*1000))
            if self.stop_event.wait(1):
                break
            # A full batch can leave queued events. Fresh collection also wakes
            # each relevant worker independently, including native comments.
            wake.wait(14 if exhausted else 29)

    def notification_loop(self):
        # Serialize external sends, but never block the local scanner.
        next_alert=0.0
        while not self.stop_event.is_set():
            self.notify_wake.clear()
            sent=0
            locked=self.notify_lock.acquire(blocking=False)
            if locked:
                try:
                    try:
                        started=time.monotonic()
                        sent=self.dm_queue.drain_live(self.notifications,source=self.source,stop_event=self.stop_event)
                        if sent:
                            self.logger.info("dm sent=%d",sent)
                            task_detail(self.logger,"dm_delivery","finished",sent=sent,state="finished",elapsed_ms=round((time.monotonic()-started)*1000))
                    except Exception as exc:
                        detail=log_error(self.logger,exc,"私信通知","处理通知队列",stage="后台任务")
                        task_detail(self.logger,"dm_delivery","failed",incident=detail.get("incident"),state="uncertain",
                                    elapsed_ms=round((time.monotonic()-started)*1000))
                    if not self.stop_event.is_set() and time.monotonic()>=next_alert:
                        next_alert=time.monotonic()+30
                        try:
                            self.alerts.tick(self)
                        except Exception as exc:
                            log_error(self.logger,exc,"数据异常提醒","计划任务调度")
                        try:
                            self.channels_login_alerts.tick(self)
                        except Exception as exc:
                            log_error(self.logger,exc,"视频号掉线提醒","本地状态检查")
                finally:
                    self.notify_lock.release()
            # A successful batch may have left more ready deliveries. Keep
            # draining at a bounded cadence rather than adding five seconds
            # per ten rows. Empty/error batches stay on the idle cadence;
            # pending retries keep their existing due_at and attempt limits.
            # A manual send holding the lock is checked again after one second.
            if self.stop_event.is_set():
                break
            if sent or not locked:
                self.stop_event.wait(1)
            else:
                # A merge window or retry may become due before the usual
                # idle interval. Never spin on already-ready failed rows.
                delay=5
                try:
                    delay=self.dm_queue.next_delivery_wait()
                except Exception as exc:
                    log_error(self.logger,exc,"私信通知","读取通知到期时间",stage="后台任务")
                self.notify_wake.wait(delay)

    def report(self, query):
        def get(name, default=""):
            return query.get(name, [default])[0]
        group=get("group")
        raw=get("accounts")
        selected=raw.split(",") if raw else []
        if len(selected)>100 or any(not x.isascii() or not x.isdigit() or len(x)>30 for x in selected) or len(group)>80:
            raise ValueError("invalid account comparison scope")
        try:
            directory={(a["platform"],str(a["id"])):a for a in catalog.accounts(self.source)}
        except sqlite3.OperationalError as exc:
            if group or "no such table" not in str(exc):
                raise
            directory={}
        keys=None
        if group:
            if group not in {a.get("group_name") for a in directory.values()}:
                raise ValueError("unknown account group")
            keys={k for k,a in directory.items() if a.get("group_name")==group}
        if selected:
            selected_keys={(p,a) for p in ("douyin","shipinhao","xhs","kuaishou","tiktok") for a in selected}
            keys=selected_keys if keys is None else keys&selected_keys
        start=datetime.fromisoformat(get("start").replace("Z", "+00:00"))
        end=datetime.fromisoformat(get("end").replace("Z", "+00:00"))
        result=build_comparison(self.store, start,end,
                            get("platform"), get("account"), get("compare"),keys,directory,
                            weekly_now=datetime.now(timezone.utc) if get("weeks")=="1" or get("calendar")=="1" else None,
                            include_calendar=get("calendar")=="1")
        result["followers"]=follower_report(self.source,start,end,directory,get("platform"),get("account"),keys)
        if get("platform") in ("","kuaishou"):
            allowed={str(a["account_id"]) for a in result["followers"]["accounts"]+result["accounts"]
                     if a["platform"]=="kuaishou"}
            if allowed:
                result["ks_exclusions"]={k:v for k,v in self.account_sync.creator_exclusions().items() if k in allowed}
        return result


def create_server(workbench: Workbench, port: int, access: Access | None = None, *, configure_bridge=True):
    access = access or Access()
    sessions=Sessions(access) if access.lan and access.session_login else None
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        # Every request, including auth, shared-model dispatch and URL parsing,
        # must return an HTTP error instead of silently dropping a connection.
        # Idle browser connections must not retain workers for two minutes.
        timeout=15

        def handle_one_request(self):
            self._response_started=False
            self._trace_id=""
            self._trace_started=0
            self._trace_status=None
            self._trace_stage="read_request"
            self._trace_error=""
            self._trace_bytes=None
            self._trace_expected=None
            self._trace_upstream=None
            try:
                super().handle_one_request()
            except (BrokenPipeError,ConnectionResetError) as exc:
                self._trace_error=type(exc).__name__
                self.close_connection=True
            except Exception as exc:
                self._trace_error=type(exc).__name__
                detail=log_error(workbench.logger,exc,"Web","HTTP 请求处理",
                                 stage=self.request_context())
                self.close_connection=True
                if not self._response_started and getattr(self,"request_version","HTTP/0.9")!="HTTP/0.9":
                    try:
                        self._headers_buffer=[]
                        self.response({"error":error_text(detail),"detail":detail},500)
                    except OSError as exc:
                        self._trace_error=type(exc).__name__
            finally:
                if self._trace_id:
                    self.server.finish_trace(self)

        def trace_stage(self,stage,*,expected=None,upstream=None,written=None,error=None):
            self._trace_stage=stage
            if expected is not None:
                self._trace_expected=expected
            if upstream is not None:
                self._trace_upstream=upstream
            if written is not None:
                self._trace_bytes=written
            if error:
                self._trace_error=error
            if self._trace_id:
                self.server.save_trace(self,False)

        def send_response(self,code,message=None):
            self._trace_status=code
            super().send_response(code,message)

        def request_context(self):
            # Do not record arbitrary query values, raw URLs or headers.
            path=getattr(self,"path","").split("?",1)[0]
            return str(getattr(self,"command","") or "")[:12]+" "+safe_route(path)

        def flush_headers(self):
            # A buffered status line has not reached the socket yet.
            if getattr(self,"_headers_buffer",None):
                self._response_started=True
            super().flush_headers()

        def dispatch_native(self):
            if not self.path.startswith("/creatorhub/"):
                return False
            # Briefly queue safe reads during a burst of local UI requests.
            # Writes still fail fast and are never replayed.
            is_dm_stream=self.command=="GET" and urlsplit(self.path).path=="/creatorhub/api/dm/stream"
            slots=self.server.native_stream_slots if is_dm_stream else self.server.native_slots
            admitted=(slots.acquire(timeout=0.75)
                      if self.command in ("GET","HEAD")
                      else slots.acquire(blocking=False))
            if not admitted:
                self.server.note("native_stream_busy" if is_dm_stream else "native_busy")
                self.response({"error":"CreatorHub 请求繁忙，请稍后刷新"},503)
                return True
            try:
                return native_request(self,workbench,access)
            finally:
                slots.release()

        def response(self, body, status=200, content_type="application/json; charset=utf-8", filename=None, cookie=None):
            if not self._response_started:
                self._headers_buffer=[]
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection=True
            if status == 401 and not sessions:
                self.send_header("WWW-Authenticate", 'Basic realm="MediaHub", charset="UTF-8"')
            if cookie is not None:
                self.send_header("Set-Cookie",cookie)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)
            if self._trace_bytes is None:
                self._trace_bytes=len(body)

        def access_denied(self, reason):
            self.server.note("access_denied")
            site=self.headers.get("Sec-Fetch-Site","")
            mode=self.headers.get("Sec-Fetch-Mode","")
            dest=self.headers.get("Sec-Fetch-Dest","")
            # Only known browser metadata; never record Host/Origin values,
            # query strings, authorization, or cookies.
            workbench.logger.warning("HTTP access denied: reason=%s route=%s site=%s mode=%s dest=%s",
                reason,self.request_context(),
                site if site in ("none","same-origin","same-site","cross-site") else "other",
                mode if mode in ("navigate","cors","no-cors","same-origin","websocket") else "other",
                dest if dest in ("document","iframe","empty","image","script") else "other")
            self.response({"error":reason,"message":"访问校验未通过；请在新标签页直接输入工作台地址，或查看运行日志"},403)
            return False

        def allowed_origin(self, write=False):
            if access.lan and getattr(self.server,"lan_retired",False):
                return self.access_denied("LAN listener retired")
            actual_port = self.server.server_address[1]
            host = f"{access.host}:{actual_port}"
            if self.headers.get("Host") != host:
                return self.access_denied("invalid host")
            origin = self.headers.get("Origin")
            expected = access.origin(actual_port)
            if (write and origin != expected) or (origin and origin != expected):
                return self.access_denied("invalid origin")
            # Opening the inert shell from a bookmark, extension or another
            # origin is ordinary browser navigation. Allow only top-level GET
            # documents, not iframes, fetch requests, or any API endpoint.
            # The existing LAN authentication and frame restrictions still apply.
            parts=urlsplit(self.path)
            shell_navigation=(not write and self.command=="GET"
                and not parts.scheme and not parts.netloc and parts.path in ("/","/creatorhub")
                and self.headers.get("Sec-Fetch-Mode")=="navigate"
                and self.headers.get("Sec-Fetch-Dest")=="document")
            if self.headers.get("Sec-Fetch-Site") in ("cross-site","same-site") and not shell_navigation:
                return self.access_denied("invalid origin")
            return True

        def lan_access_valid(self):
            if getattr(self.server,"lan_retired",False):
                return False
            if sessions:
                return sessions.valid(self.headers.get("Cookie"))
            return access.authenticated(self.headers.get("Authorization"))

        def allowed(self,write=False):
            if not self.allowed_origin(write):
                return False
            if not self.lan_access_valid():
                if sessions and self.command=="GET" and urlsplit(self.path).path=="/":
                    self.response(PAGE.with_name("lan_login.html").read_bytes(),content_type="text/html; charset=utf-8")
                else:
                    self.response({"error":"请先登录"},401)
                return False
            return True

        def do_GET(self):
            if not access.lan and bridge_request(self,workbench.shared_ai):
                return
            if self.dispatch_native():
                return
            if not self.allowed():
                return
            parts = urlsplit(self.path)
            try:
                if parts.path == "/creatorhub":
                    self.send_response(302)
                    self.send_header("Location","/?view=creatorhub")
                    self.send_header("Content-Length","0")
                    self.send_header("Cache-Control","no-store")
                    self.end_headers()
                elif parts.path == "/":
                    self.response(render_page(), content_type="text/html; charset=utf-8")
                elif parts.path == "/favicon.ico":
                    self.response(PAGE.with_name("app.ico").read_bytes(),content_type="image/x-icon")
                elif parts.path == "/health":
                    self.response({"service":"MediaHub","status":"ok"})
                elif parts.path == "/api/runtime":
                    self.response({"service":"MediaHub","pid":os.getpid(),"version":current_version()})
                elif parts.path=="/api/inbox/activity":
                    # A local queue read only. No upstream traffic or message content.
                    rows=catalog.rows(workbench.dm_queue.path,
                        "SELECT rowid AS revision FROM dm_delivery ORDER BY rowid DESC LIMIT 1")
                    self.response({"revision":rows[0]["revision"] if rows else 0})
                elif parts.path in ("/api/inbox/accounts","/api/inbox/conversations","/api/inbox/messages","/api/inbox/reply-status","/api/inbox/aggregate","/api/inbox/contact-history"):
                    try:
                        q=parse_qs(parts.query)
                        param=lambda key,default="":q.get(key,[default])[0]
                        if parts.path.endswith("/accounts"):
                            result=inbox.account_directory(workbench.source,workbench.account_order.list(workbench.source),queue=workbench.dm_queue)
                        elif parts.path.endswith("/conversations"):
                            result=inbox.conversations(workbench.source,int(param("account")),queue=workbench.dm_queue)
                        elif parts.path.endswith("/aggregate"):
                            scope=param("account","all")
                            unread=param("unread","0")
                            archived=param("archived","0")
                            leads=param("leads","0")
                            if unread not in ("0","1") or archived not in ("0","1") or leads not in ("0","1"):
                                raise ValueError("无效会话筛选")
                            result=inbox.aggregate_conversations(workbench.source,None if scope=="all" else int(scope),unread=="1",param("search"),archived=archived=="1",leads=leads=="1",queue=workbench.dm_queue)
                        elif parts.path.endswith("/contact-history"):
                            result=inbox.contact_history(workbench.source,int(param("account")),param("conv"))
                        elif parts.path.endswith("/reply-status"):
                            result=inbox.reply_status(workbench.source,int(param("account")),param("conv"))
                        else:
                            result=inbox.messages(workbench.source,int(param("account")),param("conv"),int(param("limit","30")))
                        self.response(result)
                    except ValueError as exc:
                        self.response({"error":str(exc)},400)
                    except Exception as exc:
                        detail=log_error(workbench.logger,exc,"CreatorHub","读取私信工作区")
                        self.response({"error":error_text(detail)},502)
                elif parts.path == "/api/ai-progress":
                    key=parse_qs(parts.query).get("key",[""])[0]
                    with workbench.ai_progress_lock:
                        current=workbench.ai_progress
                        progress=dict(current) if current and current["key"]==key else None
                    if progress:
                        progress.pop("key",None)
                        progress["elapsed"]=max(0,int(time.monotonic()-progress.pop("started")))
                    self.response(progress or {"stage":"idle","characters":0})
                elif parts.path == "/api/inbox-xhs-realtime":
                    account=parse_qs(parts.query).get("account",[""])[0]
                    self.response(xhs_realtime_status(workbench,int(account) if account else None))
                elif parts.path == "/api/inbox-realtime":
                    self.response(workbench.inbox_realtime.public())
                elif parts.path == "/api/inbox-sync":
                    self.response(workbench.inbox_sync.public())
                elif parts.path == "/api/http-diagnostics":
                    self.response({"pid":os.getpid(),"version":current_version(),"upstream_port":workbench.upstream_port,**self.server.listener_stats(),"transport":self.server.transport_summary()})
                elif parts.path == "/api/status":
                    self.response({**workbench.state, "upstream_port": workbench.upstream_port, "upstream_state": workbench.upstream_status.status(max_age=2),
                                   "creator_report_version":getattr(workbench,"creator_report_version",""),
                                   "local_feedback_version":workbench.interaction_probe.logged_revision,
                                   "ai_enabled": workbench.settings.get().enabled,
                                   "secure_storage": workbench.vault.available, "lan": access.lan,
                                   "native_available":not access.lan or access.native_lan,
                                   "network_configurable":True,"session_login":bool(sessions)})
                elif parts.path == "/api/network/interfaces":
                    self.response({"interfaces":local_interfaces()})
                elif parts.path == "/api/network":
                    self.response(workbench.network.public(self.server.server_address[1]))
                elif parts.path == "/api/maintenance":
                    backups=list_backups(workbench.destination.parent,limit=None)
                    self.response({"version": current_version(), "update": workbench.last_update,
                                   "update_preferences":workbench.update_preferences.read(),
                                   "backups": backups[:100], "backup_total":len(backups), "can_delete_backups":True, "schedule": workbench.backup_schedule.read(),
                                   "managed": bool(workbench.supervisor_token),
                                   "maintenance": workbench.handoff.status()})
                elif parts.path in ("/api/logs", "/api/logs/export"):
                    q = parse_qs(parts.query)
                    mode=q.get("mode",["all"])[0]
                    lines = workbench.logs.read(q.get("q", [""])[0], q.get("level", [""])[0],
                                                LOG_PAGE_MAX if parts.path.endswith("/export") else page_limit(q.get("limit",[""])[0]),mode=mode,task=q.get("task",[""])[0])
                    if parts.path.endswith("/export"):
                        if mode in ("detail","all"):
                            # The export version describes the exporting runtime,
                            # not every historical entry in the rotating log.
                            lines=["# Exporting MediaHub version: "+current_version(),
                                   "# Entries may include earlier versions. Runtime markers indicate actual startup versions.",*lines]
                        self.response("\n".join(lines).encode("utf-8"), content_type="text/plain; charset=utf-8", filename="mediahub-detail.log" if mode=="detail" else "mediahub.log")
                    elif q.get("summary",[""])[0]=="1":
                        self.response({"lines":lines,"summary":log_issue_summary(lines)})
                    else:
                        self.response(lines)
                elif parts.path == "/api/interaction-inbox/summary":
                    self.response(workbench.interaction_probe.list(workbench.source,timeline=True,summary=True))
                elif parts.path == "/api/interaction-inbox":
                    q=parse_qs(parts.query)
                    platform=q.get("platform",[""])[0]
                    selected=q.get("account",[""])[0]
                    result=workbench.interaction_probe.list(workbench.source,platform,selected,
                        q.get("category",[""])[0],int(q.get("offset",["0"])[0]),q.get("state",[""])[0],
                        include_work_comments=q.get("include_work_comments",["1"])[0]!="0",
                        timeline=q.get("timeline",["0"])[0]=="1",search=q.get("search",[""])[0])
                    if result["enabled"] and result["douyin_auto"]:
                        for entry in result["douyin_sources"]:
                            entry["automatic"]=workbench.douyin_auto.latest.get(entry["account_id"])
                    result["xhs_passive_accounts"]=workbench.xhs_auto.passive_accounts(
                        result["accounts"],selected) if result["enabled"] and result["xhs_auto"] and platform in ("","xhs") else []
                    self.response(result)
                elif parts.path == "/api/interaction-inbox/delivery":
                    self.response(workbench.interaction_probe.delivery_history())
                elif parts.path == "/api/comment-inbox/delivery":
                    self.response(workbench.comment_notifications.history())
                elif parts.path == "/api/comment-inbox/summary":
                    self.response(workbench.comment_inbox.summary(workbench.source))
                elif parts.path == "/api/comment-inbox":
                    q=parse_qs(parts.query)
                    self.response(workbench.comment_inbox.list(workbench.source,q.get("platform",[""])[0],q.get("account",[""])[0],q.get("status",[""])[0],int(q.get("offset",["0"])[0]),q.get("search",[""])[0]))
                elif parts.path.startswith("/api/catalog/"):
                    q = parse_qs(parts.query)
                    def param(key, default=""):
                        return q.get(key, [default])[0]
                    platform = param("platform")
                    if parts.path == "/api/catalog/accounts":
                        self.response(workbench.account_order.list(workbench.source, platform))
                    elif parts.path == "/api/catalog/works":
                        found = workbench.work_labels.list_works(workbench.source, platform, param("account"), param("q"), int(param("offset","0")),param("tag"),param("group"),param("sort","latest"))
                        self.response({"rows": found[:100], "has_more": len(found)>100})
                    elif parts.path == "/api/catalog/work-labels":
                        self.response(workbench.work_labels.get(platform,param("account"),param("item")))
                    elif parts.path == "/api/catalog/work-label-options":
                        self.response(workbench.work_labels.options())
                    elif parts.path == "/api/catalog/work-group":
                        self.response(workbench.work_labels.group(workbench.source,param("group"),int(param("offset","0"))))
                    elif parts.path == "/api/catalog/snapshots":
                        self.response(catalog.snapshots(workbench.store, platform, param("account"), param("item")))
                    else:
                        self.response({"error":"not found"},404)
                elif parts.path == "/api/account-sync":
                    self.response(workbench.account_sync.public())
                elif parts.path == "/api/alerts":
                    self.response(workbench.alerts.public())
                elif parts.path == "/api/schedules":
                    self.response({"plans":workbench.schedules.public(),"runs":workbench.schedules.runs()})
                elif parts.path == "/api/model":
                    self.response({**workbench.settings.public(),"shared_ai":workbench.shared_ai.public()})
                elif parts.path == "/api/notifications/log":
                    self.response(workbench.dm_queue.list())
                elif parts.path == "/api/notifications/health":
                    self.response({**workbench.dm_queue.health(),
                        "scheduler_alive":workbench.inbox_worker.is_alive(),
                        "scanner_alive":workbench.notify_scan_worker.is_alive(),
                        "sender_alive":workbench.notify_worker.is_alive(),
                        "scanner":dict(workbench.notify_scan_status),
                        "source_available":workbench.source.is_file()})
                elif parts.path == "/api/notifications":
                    self.response(workbench.notifications.public())
                elif parts.path == "/api/history":
                    self.response(workbench.history.list())
                elif parts.path.startswith("/api/history/"):
                    record_id = parts.path.split("/")[3]
                    record = workbench.history.get(record_id)
                    if record is None:
                        self.response({"error": "报告不存在"}, 404)
                    elif parts.path == f"/api/history/{record_id}/export":
                        self.response(markdown_bytes(record), content_type="text/markdown; charset=utf-8",
                                      filename="mediahub-report.md")
                    elif parts.path == f"/api/history/{record_id}/word":
                        try:
                            self.response(docx_bytes(record), content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                          filename="mediahub-report.docx")
                        except ImportError:
                            self.response({"error": "请安装 requirements-optional.txt 后重试"}, 503)
                    elif parts.path == f"/api/history/{record_id}/print":
                        self.response(printable_html(record), content_type="text/html; charset=utf-8")
                    elif parts.path == f"/api/history/{record_id}":
                        self.response(record)
                    else:
                        self.response({"error": "not found"}, 404)
                elif parts.path in ("/api/report", "/api/export", "/api/export/xlsx"):
                    report = workbench.report(parse_qs(parts.query))
                    if parts.path == "/api/export":
                        self.response(export_csv(report), content_type="text/csv; charset=utf-8",
                                      filename="mediahub-report.csv")
                    elif parts.path == "/api/export/xlsx":
                        try:
                            self.response(xlsx_bytes(report), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                          filename="mediahub-report.xlsx")
                        except ImportError:
                            self.response({"error": "请安装 requirements-optional.txt 后重试"}, 503)
                    else:
                        self.response(report)
                else:
                    self.response({"error": "not found"}, 404)
            except (ValueError, OverflowError) as exc:
                detail = log_error(workbench.logger, exc, "Web", "查询或导出", stage="参数校验")
                self.response({"error": error_text(detail), "detail": detail}, 400)
            except Exception as exc:
                # The outer handler closes disconnected clients. A second reply
                # here would produce a spurious error and another failed write.
                if self._response_started and isinstance(exc,(ConnectionResetError,BrokenPipeError)):
                    raise
                detail = log_error(workbench.logger, exc, "Web", "查询或导出")
                self.response({"error": error_text(detail), "detail": detail}, 500)

        def json_body(self,max_length=None):
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise ValueError("expected JSON")
            if max_length is None:
                max_length = BATCH_JSON_LIMITS.get(urlsplit(self.path).path, 16 * 1024)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= max_length:
                raise ValueError("invalid body length")
            return json.loads(self.rfile.read(length))

        def do_POST(self):
            route=urlsplit(self.path).path
            if sessions and route in ("/api/session/login","/api/session/logout"):
                if not self.allowed_origin(write=True):
                    return
                if route.endswith("/logout"):
                    sessions.logout(self.headers.get("Cookie"))
                    self.response({"ok":True},cookie=sessions.header(None))
                    return
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("invalid payload")
                    token,status=sessions.login(self.client_address[0],data.get("password"))
                    if token:
                        sessions.logout(self.headers.get("Cookie"))
                        self.response({"ok":True},cookie=sessions.header(token))
                    else:
                        self.response({"error":"尝试次数过多，请稍后重试" if status==429 else "密码错误"},status)
                except (ValueError,TypeError):
                    self.response({"error":"登录请求格式无效"},400)
                return
            if not access.lan and bridge_request(self,workbench.shared_ai):
                return
            if self.dispatch_native():
                return
            if not self.allowed(write=True):
                return
            parts = urlsplit(self.path)
            if parts.path == "/api/account-order":
                try:
                    payload=self.json_body()
                    if not isinstance(payload,dict):
                        raise ValueError("无效的账号排序参数")
                    result=workbench.account_order.move(workbench.source,payload.get("account_id"),payload.get("target_id"),payload.get("direction"))
                    self.response(result)
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"SQLite","保存账号顺序")
                    self.response({"error":error_text(detail),"detail":detail},500)
                return
            if parts.path == "/api/interaction-inbox/open-xhs-notifications":
                def trace(stage,state,account=None):
                    task_detail(workbench.logger,"interaction_collect",stage,platform="xhs",
                                source="browser",account_id=account,interaction_phase="open",interaction_open=state)
                account_id=None
                try:
                    payload=self.json_body()
                    if not isinstance(payload,dict) or set(payload)!={"account_id"}:
                        raise ValueError("请选择一个小红书账号")
                    account_id=payload["account_id"]
                    from .interaction_probe import capture_enabled
                    if not capture_enabled(workbench.interaction_probe.path):
                        raise ValueError("请先开启接收互动")
                    workbench.upstream_status.require()
                    trace("dispatch","requested",account_id)
                    result=catalog.open_xhs_notifications(workbench.source,workbench.upstream_port,account_id)
                    trace("finished",result["login_state"],account_id)
                    self.response(result)
                except ValueError as exc:
                    trace("deferred","invalid_request",account_id)
                    self.response({"error":str(exc)},400)
                except UpstreamUnavailable as exc:
                    trace("unavailable","upstream_unavailable",account_id)
                    self.response({"error":str(exc),"upstream":exc.state},503)
                except Exception as exc:
                    trace("failed","launch_failed",account_id)
                    log_error(workbench.logger,exc,"CreatorHub","打开小红书通知页",platform="xhs")
                    self.response({"error":"未能确认打开，请先查看本机账号浏览器或稍后重试"},502)
                return
            if parts.path == "/api/interaction-inbox/draft":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(workbench.interaction_probe.draft(workbench.source,data.get("platform"),
                        data.get("account_id"),data.get("event_id"),data.get("content")))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"互动通知","保存回复草稿")
                    self.response({"error":error_text(detail)},500)
                return
            if parts.path in ("/api/interaction-inbox/mark","/api/interaction-inbox/mark-batch"):
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    if parts.path.endswith("/mark-batch"):
                        self.response(workbench.interaction_probe.mark_batch(workbench.source,data.get("events"),data.get("handled")))
                    else:
                        self.response(workbench.interaction_probe.mark(workbench.source,data.get("platform"),
                            data.get("account_id"),data.get("event_id"),data.get("handled")))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"互动通知","保存处理状态")
                    self.response({"error":error_text(detail)},500)
                return
            if parts.path == "/api/interaction-inbox/configure":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(workbench.interaction_probe.configure(data.get("enabled"),xhs_auto=data.get("xhs_auto"),douyin_auto=data.get("douyin_auto")))
                    workbench.interaction_notify_wake.set()
                    workbench.comment_notify_wake.set()
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"互动通知","保存接收设置")
                    self.response({"error":error_text(detail)},500)
                return
            if parts.path == "/api/notifications/interactions":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(workbench.notifications.configure_interaction(data.get("name"),data.get("category"),data.get("enabled")))
                    workbench.interaction_notify_wake.set()
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"互动通知","保存推送设置")
                    self.response({"error":error_text(detail)},500)
                return
            if parts.path == "/api/notifications/comments":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(workbench.notifications.configure_comments(data.get("name"),data.get("enabled")))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"作品评论","保存评论通知设置")
                    self.response({"error":error_text(detail)},500)
                return
            if parts.path in ("/api/comment-inbox/configure","/api/comment-inbox/sync","/api/comment-inbox/mark","/api/comment-inbox/deleted","/api/comment-inbox/handle-page","/api/comment-inbox/draft","/api/comment-inbox/send"):
                data=None
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    if parts.path.endswith("/configure"):
                        result=workbench.comment_inbox.configure(data.get("enabled"))
                    elif parts.path.endswith("/deleted"):
                        result=workbench.comment_inbox.review_deleted(workbench.source,data.get("work_id"),data.get("comment_id"),data.get("deleted"))
                    elif parts.path.endswith("/handle-page"):
                        result=workbench.comment_inbox.handle_page(workbench.source,data.get("items"))
                    elif parts.path.endswith("/mark"):
                        result=workbench.comment_inbox.mark(workbench.source,data.get("work_id"),data.get("comment_id"),data.get("handled"))
                    elif parts.path.endswith("/draft"):
                        result=workbench.comment_inbox.draft(workbench.source,data.get("work_id"),data.get("comment_id"),data.get("content"))
                    elif parts.path.endswith("/send"):
                        result=workbench.comment_inbox.send_reply(workbench,data.get("work_id"),data.get("comment_id"),data.get("content"),data.get("submission_id"))
                    else:
                        result=workbench.comment_inbox.sync(workbench,data.get("work_id"))
                    self.response(result)
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"CreatorHub","作品评论同步",
                                     platform=getattr(exc,"mediahub_comment_platform",None))
                    if parts.path.endswith("/sync"):
                        task_detail(workbench.logger,"comment_collect","failed",
                                    work_id=data.get("work_id") if isinstance(data,dict) else None,
                                    incident=detail.get("incident"),state="failed")
                    self.response({"error":error_text(detail)},502)
                return
            if parts.path == "/api/inbox-xhs-realtime":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(configure_xhs_realtime(workbench,data.get("enabled")))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"CreatorHub","设置小红书实时接收")
                    self.response({"error":error_text(detail)},502)
                return
            if parts.path == "/api/inbox-realtime":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(workbench.inbox_realtime.configure(data.get("enabled")))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                return
            if parts.path == "/api/inbox-sync/configure":
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    self.response(workbench.inbox_sync.configure(data.get("enabled"),data.get("minutes"),data.get("channels_enabled")))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                return
            if parts.path=="/api/inbox/recall-window":
                if access.lan:
                    self.response({"error":"请在运行 MediaHub 的电脑上打开平台撤回入口"},403)
                    return
                try:
                    data=self.json_body()
                    if not isinstance(data,dict) or set(data)!={"account_id","conv_id","record_id","create_time"}:
                        raise ValueError("无效的消息选择")
                    self.response(inbox.recall_window(workbench,data["account_id"],data["conv_id"],
                                                      data["record_id"],data["create_time"]))
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception:
                    self.response({"error":"无法确认平台窗口状态，请查看账号浏览器。尚未撤回消息。"},502)
                return
            if parts.path in ("/api/inbox/sync","/api/inbox/history","/api/inbox/reply","/api/inbox/mark-read"):
                try:
                    data=self.json_body()
                    if not isinstance(data,dict):
                        raise ValueError("无效请求")
                    account=data.get("account_id")
                    if parts.path.endswith("/sync"):
                        retry_at=data.get("force_retry_at")
                        if account=="all":
                            if retry_at is not None:
                                raise ValueError("强制重试仅支持单个账号")
                            accepted=workbench.inbox_sync.start(workbench,automatic=False)
                            result={"state":"queued" if accepted else "busy"}
                        else:
                            result=workbench.inbox_sync.sync_one(workbench,inbox.account(workbench.source,account,experimental=True),experimental=data.get("experimental") is True,force_retry_at=retry_at)
                    elif parts.path.endswith("/history"):
                        result=workbench.inbox_sync.manual_history(workbench,account,data.get("conv_id"))
                    elif parts.path.endswith("/mark-read"):
                        result=inbox.mark_read(workbench,account,data.get("conv_id"))
                    else:
                        result=inbox.reply(workbench,account,data.get("conv_id"),data.get("text"),data.get("key"))
                    self.response(result)
                except ValueError as exc:
                    self.response({"error":str(exc)},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"CreatorHub","私信操作")
                    self.response({"error":error_text(detail),"uncertain":parts.path.endswith("/reply")},502)
                return
            if parts.path == "/api/inbox-sync":
                try:
                    workbench.inbox_sync.start(workbench,automatic=True)
                    self.response(workbench.inbox_sync.public(),202)
                except (RuntimeError,OSError) as exc:
                    detail=log_error(workbench.logger,exc,"CreatorHub","启动聚合私信同步")
                    self.response({"error":error_text(detail)},503)
                return
            if parts.path == "/api/http-diagnostics/browser":
                try:
                    payload=self.json_body()
                    if not isinstance(payload,list) or not 1<=len(payload)<=20:
                        raise ValueError("invalid browser diagnostics")
                    self.server.browser_events(payload)
                    self.response({"ok":True})
                except (ValueError,TypeError):
                    self.response({"error":"invalid browser diagnostics"},400)
                return
            if parts.path == "/api/network":
                try:
                    result=workbench.network.save_and_apply(self.json_body(),self.server.server_address[1])
                    self.response(result)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"网络访问","保存局域网设置")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,(ValueError,OSError)) else 500)
                return
            if parts.path in ("/api/alerts/create","/api/alerts/enable","/api/alerts/delete"):
                try:
                    payload=self.json_body()
                    if not isinstance(payload,dict):
                        raise ValueError("invalid payload")
                    if parts.path.endswith("/create"):
                        result=workbench.alerts.create(payload,workbench)
                    elif parts.path.endswith("/enable"):
                        result=workbench.alerts.enable(payload.get("id"),payload.get("enabled"))
                    else:
                        result=workbench.alerts.delete(payload.get("id"))
                    self.response(result)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"数据异常提醒","配置规则")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 502)
                return
            if parts.path in ("/api/schedules/create","/api/schedules/enable","/api/schedules/delete"):
                try:
                    payload=self.json_body()
                    if not isinstance(payload,dict):
                        raise ValueError("invalid payload")
                    if parts.path.endswith("/create"):
                        result=workbench.schedules.create(payload,workbench.notifications)
                    elif parts.path.endswith("/enable"):
                        result=workbench.schedules.enable(payload.get("id"),payload.get("enabled"))
                    else:
                        result=workbench.schedules.delete(payload.get("id"))
                    self.response(result)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"自动运营报告","计划配置")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 500)
                return
            if parts.path in ("/api/maintenance/backup-delete","/api/maintenance/backup-cleanup"):
                if not workbench.maintenance_lock.acquire(blocking=False):
                    self.response({"error":"已有维护任务正在运行"},409)
                    return
                try:
                    pending=workbench.handoff.status() or {}
                    if pending.get("state") in ("queued","running","restarting"):
                        self.response({"error":"更新或恢复任务尚未完成，暂不能清理备份"},409)
                        return
                    payload=self.json_body()
                    if not isinstance(payload,dict) or payload.get("confirm") is not True:
                        raise ValueError("maintenance confirmation required")
                    ident=payload.get("id") if parts.path.endswith("/backup-delete") else None
                    if parts.path.endswith("/backup-delete") and not isinstance(ident,str):
                        raise ValueError("invalid backup ID")
                    result=cleanup_backups(workbench.destination.parent,ident)
                    workbench.logger.info("backup cleanup removed=%d skipped=%d",len(result["removed"]),len(result["skipped"]))
                    self.response(result)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"系统维护","清理历史备份")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 500)
                finally:
                    workbench.maintenance_lock.release()
                return
            if parts.path in ("/api/maintenance/install", "/api/maintenance/restore", "/api/maintenance/schedule"):
                if not workbench.maintenance_lock.acquire(blocking=False):
                    self.response({"error":"已有维护任务正在运行"},409)
                    return
                try:
                    payload = self.json_body()
                    if not isinstance(payload,dict):
                        raise ValueError("invalid payload")
                    if parts.path.endswith("/schedule"):
                        self.response(workbench.backup_schedule.set_enabled(payload.get("enabled")))
                        return
                    if not workbench.supervisor_token:
                        self.response({"error":"请先以托盘模式启动 MediaHub 后再执行维护"},403)
                        return
                    if payload.get("confirm") is not True:
                        raise ValueError("maintenance confirmation required")
                    if parts.path.endswith("/install"):
                        last = workbench.last_update or {}
                        target = payload.get("filename")
                        if not last.get("staged") or target != last.get("filename"):
                            raise ValueError("download and verify update first")
                        result = workbench.handoff.queue(workbench.supervisor_token,"update",target)
                    else:
                        target = payload.get("id")
                        if not any(b["id"]==target for b in list_backups(workbench.destination.parent)):
                            raise ValueError("invalid backup ID")
                        result = workbench.handoff.queue(workbench.supervisor_token,"restore",target)
                    self.response(result)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"系统维护",parts.path.rsplit("/",1)[-1])
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 502)
                finally:
                    workbench.maintenance_lock.release()
                return
            if parts.path in ("/api/maintenance/backup", "/api/maintenance/check", "/api/maintenance/stage", "/api/maintenance/preferences"):
                if not workbench.maintenance_lock.acquire(blocking=False):
                    self.response({"error": "已有维护任务正在运行"}, 409)
                    return
                try:
                    if parts.path.endswith("/backup"):
                        result = backup(workbench.destination.parent)
                    else:
                        payload = self.json_body()
                        if not isinstance(payload, dict):
                            raise ValueError("invalid payload")
                        defaults=workbench.update_preferences.read()
                        preferences=workbench.update_preferences.save(payload.get("channel",defaults["channel"]),
                                                                     payload.get("proxy",defaults["proxy"]))
                        workbench.last_update=None
                        if parts.path.endswith("/preferences"):
                            result=preferences
                        elif parts.path.endswith("/check"):
                            result=release(preferences["channel"])
                            workbench.last_update=result
                        else:
                            result=stage_update(workbench.destination.parent, preferences["channel"], preferences["proxy"])
                            workbench.last_update=result
                    workbench.logger.info("maintenance completed operation=%s", parts.path.rsplit("/",1)[-1])
                    self.response(result)
                except Exception as exc:
                    detail = log_error(workbench.logger, exc, "系统维护", parts.path.rsplit("/",1)[-1])
                    self.response({"error": error_text(detail), "detail": detail}, 502)
                finally:
                    workbench.maintenance_lock.release()
                return
            if parts.path == "/api/upstream/retry":
                state = workbench.upstream_status
                with state.lock:
                    if not state.managed or not state.exited or state.retry.is_set():
                        self.response({"error":"后台正在启动或运行，或由其他程序管理"},409)
                        return
                    state.retry.set()
                self.response({"accepted":True})
                return
            if parts.path == "/api/catalog/work-labels":
                try:
                    payload=self.json_body()
                    if not isinstance(payload,dict):
                        raise ValueError("invalid payload")
                    self.response(workbench.work_labels.save(workbench.source,payload))
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"作品数据","保存标签及关联组")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 502)
                return
            if parts.path in ("/api/catalog/login-start", "/api/catalog/login-poll", "/api/catalog/account-meta"):
                payload={}
                try:
                    payload = self.json_body()
                    if not isinstance(payload, dict):
                        raise ValueError("invalid payload")
                    workbench.upstream_status.require()
                    if parts.path.endswith("/account-meta"):
                        self.response(catalog.account_meta(workbench.source, workbench.upstream_port, payload))
                        return
                    # The visible login window belongs to the host computer.
                    with workbench.login_lock:
                        now = time.monotonic()
                        workbench.login_tasks = {k:v for k,v in workbench.login_tasks.items() if now-v<1800}
                        if parts.path.endswith("/login-start"):
                            result = catalog.login_start(workbench.source, workbench.upstream_port, payload)
                            workbench.login_tasks[result["task_id"]] = now
                        else:
                            task = payload.get("task_id")
                            if not isinstance(task,str) or task not in workbench.login_tasks:
                                raise ValueError("unknown login task")
                            result = catalog.login_poll(workbench.upstream_port, task)
                            if result["status"] in ("confirmed","error","expired"):
                                workbench.login_tasks.pop(task,None)
                        self.response(result)
                except UpstreamUnavailable as exc:
                    self.response({"error":str(exc),"upstream":exc.state},503)
                except Exception as exc:
                    operation={"/api/catalog/login-start":"启动账号登录","/api/catalog/login-poll":"查询登录状态","/api/catalog/account-meta":"保存账号分组"}[parts.path]
                    context=payload if isinstance(payload,dict) else {}
                    platform=context.get("platform")
                    account=context.get("account_id")
                    scope=context.get("scope")
                    detail = log_error(workbench.logger, exc, "CreatorHub", operation, host="127.0.0.1",
                        platform=platform if platform in ("douyin","shipinhao","xhs","kuaishou","tiktok") else "",
                        account=str(account) if type(account) is int else "",
                        stage=scope if scope in ("read","creator","auto") else operation)
                    status=exc.code if isinstance(exc,catalog.HTTPError) and exc.code in (400,401,403,404,409,422,503) else 400 if isinstance(exc,ValueError) else 502
                    self.response({"error":error_text(detail),"detail":detail},status)
                return
            if parts.path == "/api/account-sync/rendered":
                try:
                    payload=self.json_body()
                    run_id=payload.get("run_id") if isinstance(payload,dict) else None
                    recorded=workbench.account_sync.mark_rendered(run_id,workbench.logger)
                    self.response({"recorded":recorded})
                except ValueError:
                    self.response({"error":"无效的作品同步记录"},400)
                return
            if parts.path == "/api/account-sync/configure":
                try:
                    payload=self.json_body()
                    if not isinstance(payload,dict):
                        raise ValueError("invalid payload")
                    self.response(workbench.account_sync.configure(workbench.source,payload.get("account_id"),payload.get("hours"),payload.get("enabled")))
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"CreatorHub","配置定时作品同步")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 502)
                return
            if parts.path == "/api/catalog/sync-account":
                try:
                    payload = self.json_body()
                    if not isinstance(payload, dict):
                        raise ValueError("invalid payload")
                    result = workbench.account_sync.submit(workbench, payload.get("account_id"))
                    self.response(result)
                except UpstreamUnavailable as exc:
                    self.response({"error":str(exc),"upstream":exc.state},503)
                except Exception as exc:
                    detail = log_error(workbench.logger, exc, "CreatorHub", "自有作品同步", host="127.0.0.1", stage=f"HTTP 127.0.0.1:{workbench.upstream_port}{parts.path}")
                    self.response({"error":error_text(detail),"detail":detail},400 if isinstance(exc,ValueError) else 502)
                return
            if parts.path == "/api/logs/clear":
                try:
                    workbench.logs.clear(workbench.logger)
                    self.response({"cleared": True})
                except OSError as exc:
                    detail = log_error(workbench.logger, exc, "日志", "清理日志")
                    self.response({"error": error_text(detail), "detail": detail}, 500)
                return
            if parts.path == "/api/sync":
                self.response(workbench.refresh())
                return
            if parts.path.startswith("/api/notifications/"):
                try:
                    payload = self.json_body()
                    if not isinstance(payload, dict):
                        raise ValueError("invalid payload")
                    if parts.path == "/api/notifications/add":
                        self.response(workbench.notifications.add(payload.get("name"), payload.get("url"), payload.get("secret", ""),
                            payload.get("dm_enabled", False), payload.get("platform", ""), payload.get("account", ""),payload.get("provider","feishu")))
                    elif parts.path == "/api/notifications/delete":
                        self.response(workbench.notifications.delete(payload.get("name")))
                    elif parts.path in ("/api/notifications/test", "/api/notifications/report"):
                        if not workbench.notify_lock.acquire(blocking=False):
                            self.response({"error": "已有推送正在执行"}, 409)
                            return
                        try:
                            message = "MediaHub Webhook 通知测试"
                            if parts.path.endswith("/report"):
                                record = workbench.history.get(payload.get("report_id"))
                                if record is None:
                                    self.response({"error": "请先选择历史报告"}, 404)
                                    return
                                message = report_summary(record)
                            results = workbench.notifications.send(payload.get("names"), message)
                            workbench.logger.info("notification sent=%d failed=%d",
                                sum(r["status"] == "sent" for r in results),
                                sum(r["status"] == "failed" for r in results))
                            for result in results:
                                if result.get("detail"):
                                    workbench.logger.error("failure %s", json.dumps(result["detail"], ensure_ascii=False, separators=(",", ":")))
                            self.response(results)
                        finally:
                            workbench.notify_lock.release()
                    else:
                        self.response({"error": "not found"}, 404)
                except (ValueError, TypeError, UnicodeError) as exc:
                    detail = log_error(workbench.logger, exc, "Webhook", "通知配置", stage="参数校验")
                    self.response({"error": error_text(detail), "detail": detail}, 400)
                except Exception as exc:
                    detail = log_error(workbench.logger, exc, "Webhook", "通知操作")
                    self.response({"error": error_text(detail), "detail": detail}, 502)
                return
            if parts.path == "/api/model":
                try:
                    result=workbench.settings.update(self.json_body())
                    workbench.shared_ai.invalidate()
                    self.response({**result,"shared_ai":workbench.shared_ai.public()})
                except (ValueError, TypeError, UnicodeError) as exc:
                    detail = log_error(workbench.logger, exc, "AI", "保存模型设置", stage="参数校验")
                    self.response({"error": error_text(detail), "detail": detail}, 400)
                except Exception as exc:
                    detail = log_error(workbench.logger, exc, "AI", "保存模型设置", stage="本地配置或凭据库")
                    self.response({"error": error_text(detail), "detail": detail}, 500)
                return
            if parts.path.startswith("/api/history/") and parts.path.endswith("/delete"):
                record_id = parts.path.split("/")[3]
                self.response({"deleted": workbench.history.delete(record_id)})
                return
            if parts.path in ("/api/ai-manual/prepare","/api/ai-manual/preview","/api/ai-manual/import"):
                try:
                    if parts.path.endswith("/prepare"):
                        report=workbench.report(parse_qs(parts.query))
                        result=workbench.history.prepare_manual(report,workbench.settings.get())
                    else:
                        data=self.json_body(max_length=1200000)
                        if not isinstance(data,dict) or set(data)!={"response"}:
                            raise ValueError("请粘贴完整 AI 回传 JSON")
                        result=(workbench.history.preview_manual(data["response"]) if parts.path.endswith("/preview")
                                else workbench.history.import_manual(data["response"]))
                    self.response(result)
                except (ValueError,TypeError,UnicodeError,RecursionError) as exc:
                    # Parser errors may contain fragments of the submitted report.
                    message=str(exc) if isinstance(exc,ValueError) and str(exc).startswith(("暂无有效","请粘贴","回传","报告正文","找不到","该报告","该任务")) else "分析参数或回传格式无效"
                    self.response({"error":message},400)
                except Exception as exc:
                    detail=log_error(workbench.logger,exc,"AI","手动报告",stage="本地数据")
                    self.response({"error":error_text(detail),"detail":detail},500)
                return
            if parts.path == "/api/local-report":
                from .local_report import MODEL,STYLES,generate as local_generate
                from .report_collection import request_missing
                from .report_insights import request_insights
                query=parse_qs(parts.query)
                query.pop("calendar",None)
                query.pop("weeks",None)
                try:
                    style=query.pop("style",["standard"])[0]
                    if style not in STYLES:
                        raise ValueError("invalid report style")
                    report=workbench.report(query)
                    collection={}
                    if query.get("collect")==["1"]:
                        collection=request_missing(workbench,report)
                        request_insights(workbench,report)
                    version=getattr(workbench,"creator_report_version","")
                    feedback_version=workbench.interaction_probe.logged_revision
                    markdown=local_generate(report,workbench,style)
                    result={"markdown":markdown,"collection":collection,"creator_report_version":version,
                            "local_feedback_version":feedback_version}
                    if query.get("save")==["1"]:
                        result["id"]=workbench.history.save(report,MODEL,markdown)["id"]
                    self.response(result)
                except (ValueError,KeyError,TypeError):
                    self.response({"error":"请检查报告日期和账号范围"},400)
                except Exception:
                    workbench.logger.exception("Local report generation failed")
                    self.response({"error":"本地报告暂时无法生成，请检查同步状态"},500)
                return
            if parts.path != "/api/ai-report":
                self.response({"error": "not found"}, 404)
                return
            model = workbench.settings.get()
            if not model.enabled:
                self.response({"error": "尚未配置 AI 模型"}, 400)
                return
            if not workbench.ai_lock.acquire(blocking=False):
                self.response({"error": "已有报告正在生成"}, 409)
                return
            key=parse_qs(parts.query).get("progress_key",[""])[0]
            key=key if re.fullmatch(r"[a-f0-9]{32}",key) else ""
            started=time.monotonic()
            def progress(stage,characters=0):
                if not key:
                    return
                with workbench.ai_progress_lock:
                    workbench.ai_progress={"key":key,"stage":stage,"characters":characters,"started":started}
            progress("preparing")
            non_streaming=parse_qs(parts.query).get("response_mode")==["json"]
            report_stage = "读取报告统计数据"
            try:
                report = workbench.report(parse_qs(parts.query))
                if not has_report_metrics(report):
                    self.response({"error": "暂无有效作品或粉丝指标，请先同步账号数据"}, 400)
                    return
                report_stage = "调用模型接口 /chat/completions"
                if non_streaming:
                    markdown=generate(report,model,progress=progress if key else None,stream=False)
                else:
                    markdown = generate(report, model, progress=progress) if key else generate(report, model)
                progress("saving",len(markdown))
                report_stage = "保存本地报告"
                record = workbench.history.save(report, model.model, markdown)
                progress("done",len(markdown))
                self.response(record)
            except Exception as exc:
                detail = log_error(workbench.logger, exc, "AI", "生成运营报告",
                                   stage=report_stage, host=service_host(model.base_url), model=model.model)
                failure={"error":error_text(detail),"detail":detail}
                if isinstance(exc,ValueError) and str(exc)=="AI stream incomplete" and not non_streaming:
                    failure["retry_mode"]="json"
                self.response(failure,502)
            finally:
                with workbench.ai_progress_lock:
                    if key and workbench.ai_progress and workbench.ai_progress["key"]==key and workbench.ai_progress["stage"]!="done":
                        workbench.ai_progress["stage"]="failed"
                workbench.ai_lock.release()

        def native_only(self):
            if not self.dispatch_native():
                self.response({"error":"method not allowed"},405)
        # The stdlib silently catches TimeoutError from do_*.
        def guarded(method):
            def dispatch(self):
                self.connection.settimeout(120)
                trace=self.headers.get("X-MediaHub-Trace","")
                if self.command=="GET" and self.path.startswith("/creatorhub/api/"):
                    # Resource requests (such as images) cannot attach a custom
                    # fetch header; retain a server-only trace for those too.
                    self._trace_id=trace if re.fullmatch(r"[a-f0-9]{24}",trace) else uuid.uuid4().hex[:24]
                    self._trace_started=time.monotonic()
                    self.trace_stage("dispatch")
                try:
                    return method(self)
                except TimeoutError as exc:
                    self._trace_error=type(exc).__name__
                    self.server.note("dispatch_timeout")
                    detail=log_error(workbench.logger,exc,"Web","HTTP 请求超时",stage=self.request_context())
                    if not self._response_started:
                        self._headers_buffer=[]
                        self.response({"error":error_text(detail),"detail":detail},504)
                    self.close_connection=True
            return dispatch
        do_GET=guarded(do_GET)
        do_POST=guarded(do_POST)
        do_PUT=do_PATCH=do_DELETE=do_HEAD=guarded(native_only)

    class LocalServer(TransportDiagnostics,ThreadingHTTPServer):
        # Browser startup can issue dozens of parallel requests. Do not rely on
        # the small default socketserver backlog of older Python versions.
        request_queue_size=128
        bridge_server=None
        bridge_thread=None
        max_workers=64
        max_native=16
        max_native_streams=8

        def __init__(self,*args,**kwargs):
            self.worker_slots=threading.BoundedSemaphore(self.max_workers)
            self.native_slots=threading.BoundedSemaphore(self.max_native)
            self.native_stream_slots=threading.BoundedSemaphore(self.max_native_streams)
            self.stats_lock=threading.Lock()
            self.stats={"accepted":0,"active":0,"rejected":0,"thread_errors":0,"native_busy":0,"native_stream_busy":0,"dispatch_timeout":0,"access_denied":0}
            self.init_transport_diagnostics(workbench.logger,workbench.upstream_port)
            super().__init__(*args,**kwargs)

        def note(self,key,delta=1):
            with self.stats_lock:
                self.stats[key]+=delta

        def listener_stats(self):
            with self.stats_lock:
                return {**self.stats,"max_workers":self.max_workers,"max_native":self.max_native,"max_native_streams":self.max_native_streams}

        def reject_connection(self,request):
            # Read the request headers before replying: closing a socket with
            # unread incoming data can abort the response (WinError 10053).
            # The accept thread must remain bounded even for idle/slow clients.
            raw=b'HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: 16\r\nConnection: close\r\nRetry-After: 2\r\n\r\n{"error":"busy"}'
            deadline=time.monotonic()+0.25
            headers=bytearray()
            try:
                while b"\r\n\r\n" not in headers and len(headers)<16384:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:
                        break
                    request.settimeout(remaining)
                    chunk=request.recv(min(4096,16384-len(headers)))
                    if not chunk:
                        return
                    headers.extend(chunk)
            except OSError:
                pass
            finally:
                # No parsing, authentication bypass or application dispatch:
                # every overload response is the same and contains no data.
                try:
                    request.settimeout(0.25)
                    request.sendall(raw)
                    request.shutdown(socket.SHUT_WR)
                    # Half-close first, then drain in-flight bytes with a
                    # single deadline and byte cap so the peer sees the reply.
                    deadline=time.monotonic()+0.25
                    budget=65536
                    while budget>0:
                        remaining=deadline-time.monotonic()
                        if remaining<=0:
                            break
                        request.settimeout(remaining)
                        chunk=request.recv(min(4096,budget))
                        if not chunk:
                            break
                        budget-=len(chunk)
                except OSError:
                    pass
                finally:
                    self.close_request(request)

        def process_request(self,request,client_address):
            self.note("accepted")
            if not self.worker_slots.acquire(blocking=False):
                self.note("rejected")
                self.reject_connection(request)
                return
            self.note("active")
            try:
                super().process_request(request,client_address)
            except (RuntimeError,OSError) as exc:
                self.note("active",-1)
                self.worker_slots.release()
                self.note("thread_errors")
                self.reject_connection(request)
                log_error(workbench.logger,exc,"Web","无法启动 HTTP 请求线程",stage="统一网页监听")

        def process_request_thread(self,request,client_address):
            try:
                super().process_request_thread(request,client_address)
            finally:
                self.note("active",-1)
                self.worker_slots.release()

        def handle_error(self,request,client_address):
            exc=sys.exc_info()[1]
            if exc is not None and not isinstance(exc,(BrokenPipeError,ConnectionResetError)):
                log_error(workbench.logger,exc,"Web","HTTP 连接处理",stage="统一网页监听")

        def server_close(self):
            self.close_transport_diagnostics()
            if self.bridge_server:
                self.bridge_server.shutdown()
                self.bridge_server.server_close()
                self.bridge_thread.join(timeout=3)
                self.bridge_server=None
            super().server_close()

    server = LocalServer((access.host, port), Handler)
    try:
        if not configure_bridge:
            return access.wrap(server)
        workbench.shared_ai.public_port=server.server_address[1]
        if access.lan:
            # LAN listener stays authenticated. Internal model traffic
            # uses a separate, ephemeral loopback-only listener.
            class BridgeHandler(BaseHTTPRequestHandler):
                def log_message(self,*args):
                    pass
                def do_GET(self):
                    if not bridge_request(self,workbench.shared_ai):
                        self.send_error(404)
                do_POST=do_GET
            server.bridge_server=ThreadingHTTPServer(("127.0.0.1",0),BridgeHandler)
            workbench.shared_ai.configure(server.bridge_server.server_address[1])
            server.bridge_thread=threading.Thread(target=server.bridge_server.serve_forever,daemon=True)
            server.bridge_thread.start()
        else:
            workbench.shared_ai.configure(server.server_address[1])
        return access.wrap(server)
    except Exception:
        server.server_close()
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=DEFAULT_DB)
    parser.add_argument("--destination", type=Path, default=DEFAULT_STORE)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--upstream-port", type=int, default=8000)
    args = parser.parse_args()
    with instance_lock(args.destination.parent):
        workbench = Workbench(args.source, args.destination, args.upstream_port)
        with network_servers(workbench,args.port) as server:
            workbench.start_workers()
            print("MediaHub: http://127.0.0.1:" + str(server.server_address[1]), flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                workbench.stop_workers()
                workbench.join_workers()


if __name__ == "__main__":
    main()
