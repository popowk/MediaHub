"""Loopback-only analytics workbench; upstream remains a separate local service."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from .ai import generate
from .vault import Vault
from .dm_queue import DMQueue
from .history import History, markdown_bytes
from .exports import xlsx_bytes, docx_bytes, printable_html
from .settings import ModelSettings
from .notifications import Notifications, report_summary
from .metrics import Store
from .report import build_report, export_csv
from .upstream import sync, DEFAULT_DB, DEFAULT_STORE

PAGE = Path(__file__).with_name("workbench.html")


class Workbench:
    def __init__(self, source: Path, destination: Path, upstream_port: int, interval: int = 900):
        self.source, self.destination = source, destination
        self.upstream_port = upstream_port
        self.interval = interval
        self.store = Store(destination)
        self.lock = threading.Lock()
        self.ai_lock = threading.Lock()
        self.vault = Vault(destination.parent)
        self.settings = ModelSettings(destination.parent / "model.json", self.vault)
        self.history = History(destination.parent / "reports.sqlite")
        self.notifications = Notifications(self.vault)
        self.dm_queue = DMQueue(destination.parent / "notifications.sqlite")
        self.notify_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.state = {"status": "waiting", "time": None}
        self.logger = logging.getLogger("mediahub.workbench")
        self.logger.setLevel(logging.INFO)
        log_path = destination.parent / "logs"
        log_path.mkdir(parents=True, exist_ok=True)
        if not self.logger.handlers:
            handler = RotatingFileHandler(log_path / "workbench.log", maxBytes=1048576,
                                          backupCount=5, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self.logger.addHandler(handler)
        self.worker = threading.Thread(target=self.loop, daemon=True)

    def refresh(self):
        if not self.lock.acquire(blocking=False):
            return {"status": "busy"}
        try:
            stamp = datetime.now(timezone.utc).isoformat()
            if not self.source.is_file():
                self.state = {"status": "waiting", "time": stamp, "message": "请先在 CreatorHub 登录并同步自己的作品"}
            else:
                result = sync(self.source, self.destination)
                self.state = {"status": "ok", "time": stamp, **result}
                self.logger.info("sync processed=%d skipped=%d", result["processed"], result["skipped"])
        except Exception as exc:
            incident = uuid.uuid4().hex[:12]
            self.logger.error("sync failed incident=%s exception=%s", incident, type(exc).__name__)
            self.state = {"status": "error", "time": datetime.now(timezone.utc).isoformat(),
                          "incident": incident, "message": type(exc).__name__}
        finally:
            self.lock.release()
        return dict(self.state)

    def loop(self):
        next_sync = 0.0
        while not self.stop_event.is_set():
            if time.monotonic() >= next_sync:
                self.refresh()
                next_sync = time.monotonic() + self.interval
            if self.notify_lock.acquire(blocking=False):
                try:
                    added = self.dm_queue.scan(self.source, self.notifications)
                    sent = self.dm_queue.drain(self.notifications)
                    if added or sent:
                        self.logger.info("dm queued=%d sent=%d", added, sent)
                except Exception as exc:
                    self.logger.error("dm scan failed incident=%s exception=%s", uuid.uuid4().hex[:12], type(exc).__name__)
                finally:
                    self.notify_lock.release()
            self.stop_event.wait(min(30, self.interval))

    def report(self, query):
        def get(name, default=""):
            return query.get(name, [default])[0]
        return build_report(self.store, datetime.fromisoformat(get("start").replace("Z", "+00:00")),
                            datetime.fromisoformat(get("end").replace("Z", "+00:00")),
                            get("platform"), get("account"))


def create_server(workbench: Workbench, port: int):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def response(self, body, status=200, content_type="application/json; charset=utf-8", filename=None):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def allowed(self, write=False):
            actual_port = self.server.server_address[1]
            host = f"127.0.0.1:{actual_port}"
            if self.headers.get("Host") != host:
                self.response({"error": "invalid host"}, 403)
                return False
            origin = self.headers.get("Origin")
            if (write and origin != f"http://{host}") or (origin and origin != f"http://{host}"):
                self.response({"error": "invalid origin"}, 403)
                return False
            return True

        def do_GET(self):
            if not self.allowed():
                return
            parts = urlsplit(self.path)
            try:
                if parts.path == "/":
                    self.response(PAGE.read_bytes(), content_type="text/html; charset=utf-8")
                elif parts.path == "/api/status":
                    self.response({**workbench.state, "upstream_port": workbench.upstream_port,
                                   "ai_enabled": workbench.settings.get().enabled,
                                   "secure_storage": workbench.vault.available})
                elif parts.path == "/api/model":
                    self.response(workbench.settings.public())
                elif parts.path == "/api/notifications/log":
                    self.response(workbench.dm_queue.list())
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
            except (ValueError, OverflowError):
                self.response({"error": "日期区间或筛选条件无效"}, 400)
            except Exception as exc:
                incident = uuid.uuid4().hex[:12]
                workbench.logger.error("request failed incident=%s exception=%s", incident, type(exc).__name__)
                self.response({"error": "读取失败", "incident": incident}, 500)

        def json_body(self):
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise ValueError("expected JSON")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError("invalid body length")
            return json.loads(self.rfile.read(length))

        def do_POST(self):
            if not self.allowed(write=True):
                return
            parts = urlsplit(self.path)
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
                            payload.get("dm_enabled", False), payload.get("platform", ""), payload.get("account", "")))
                    elif parts.path == "/api/notifications/delete":
                        self.response(workbench.notifications.delete(payload.get("name")))
                    elif parts.path in ("/api/notifications/test", "/api/notifications/report"):
                        if not workbench.notify_lock.acquire(blocking=False):
                            self.response({"error": "已有推送正在执行"}, 409)
                            return
                        try:
                            message = "MediaHub 飞书通知测试"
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
                            self.response(results)
                        finally:
                            workbench.notify_lock.release()
                    else:
                        self.response({"error": "not found"}, 404)
                except (ValueError, TypeError, UnicodeError):
                    self.response({"error": "通知配置无效或未选择目标"}, 400)
                except Exception as exc:
                    incident = uuid.uuid4().hex[:12]
                    workbench.logger.error("notification failed incident=%s exception=%s", incident, type(exc).__name__)
                    self.response({"error": "推送失败 · " + incident}, 502)
                return
            if parts.path == "/api/model":
                try:
                    self.response(workbench.settings.update(self.json_body()))
                except (ValueError, TypeError, UnicodeError):
                    self.response({"error": "模型配置无效；远程地址须为 HTTPS"}, 400)
                except Exception as exc:
                    incident = uuid.uuid4().hex[:12]
                    workbench.logger.error("model save failed incident=%s exception=%s", incident, type(exc).__name__)
                    self.response({"error": "配置保存失败 · " + incident}, 500)
                return
            if parts.path.startswith("/api/history/") and parts.path.endswith("/delete"):
                record_id = parts.path.split("/")[3]
                self.response({"deleted": workbench.history.delete(record_id)})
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
            try:
                report = workbench.report(parse_qs(parts.query))
                if not any(m["covered"] for m in report["totals"].values()):
                    self.response({"error": "缺少可比较的历史快照"}, 400)
                    return
                record = workbench.history.save(report, model.model, generate(report, model))
                self.response(record)
            except Exception as exc:
                incident = uuid.uuid4().hex[:12]
                workbench.logger.error("AI report failed incident=%s exception=%s", incident, type(exc).__name__)
                self.response({"error": "AI 报告生成失败 · " + incident}, 502)
            finally:
                workbench.ai_lock.release()

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=DEFAULT_DB)
    parser.add_argument("--destination", type=Path, default=DEFAULT_STORE)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--upstream-port", type=int, default=8000)
    args = parser.parse_args()
    workbench = Workbench(args.source, args.destination, args.upstream_port)
    with create_server(workbench, args.port) as server:
        workbench.worker.start()
        print(f"MediaHub: http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            workbench.stop_event.set()


if __name__ == "__main__":
    main()
