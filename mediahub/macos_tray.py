"""macOS menu bar controller. AppKit is accessed exclusively by the main thread."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import queue
from pathlib import Path
import threading

from .supervisor import Supervisor, open_workbench
from .instance import instance_lock
from .autostart import install as install_autostart, remove as remove_autostart
from .diagnostics import describe, display


class Worker:
    """The worker owns all blocking service operations; it never receives AppKit objects."""
    def __init__(self, supervisor, logger, no_open=False):
        self.supervisor = supervisor
        self.logger = logger
        self.no_open = no_open
        self.commands = queue.Queue(maxsize=8)
        self.events = queue.Queue()
        self.actions = {
            "start": supervisor.start, "stop": supervisor.stop,
            "restart": supervisor.restart, "open": open_workbench,
            "autostart_on": install_autostart, "autostart_off": remove_autostart,
            "quit": supervisor.stop,
        }

    def submit(self, command):
        if command not in self.actions:
            return False
        try:
            self.commands.put_nowait(command)
            return True
        except queue.Full:
            return False

    def emit_status(self):
        state = self.supervisor.status()
        title = ("网页无响应" if state.get("health_failures",0)>=3 else "运行中") if state["running"] else "等待重试" if state["wanted"] else "已停止"
        self.events.put(("status", title))

    def execute(self, command):
        try:
            self.actions[command]()
            self.events.put(("message", {
                "autostart_on": "已启用登录启动", "autostart_off": "已关闭登录启动",
            }.get(command, "")))
            if command == "quit":
                self.events.put(("quit", ""))
                return False
        except Exception as exc:
            detail = describe(exc, "macOS 菜单栏", command)
            self.logger.error("%s", display(detail))
            self.events.put(("message", display(detail)))
        self.emit_status()
        return True

    def run(self):
        self.execute("start")
        if not self.no_open:
            self.execute("open")
        while True:
            try:
                command = self.commands.get(timeout=2)
            except queue.Empty:
                try:
                    self.supervisor.tick()
                    self.emit_status()
                except Exception as exc:
                    detail = describe(exc, "macOS 菜单栏", "后台服务检查")
                    self.logger.error("%s", display(detail))
                    self.events.put(("message", display(detail)))
                continue
            if not self.execute(command):
                return


def run(no_open=False):
    # Import Cocoa only on macOS, and only in the main-thread entry point.
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("macOS menu bar must run on the main thread")
    from AppKit import (NSApplication, NSApplicationActivationPolicyAccessory,
                        NSStatusBar, NSVariableStatusItemLength, NSMenu, NSMenuItem, NSImage)
    from Foundation import NSObject, NSTimer, NSRunLoop, NSRunLoopCommonModes
    import objc

    supervisor = Supervisor()
    logs = supervisor.root / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("mediahub.macos_tray")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(logs / "tray.log", maxBytes=1048576,
                                      backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    worker = Worker(supervisor, logger, no_open)

    class MediaHubMenuController(NSObject):
        @objc.python_method
        def configure(self, app):
            self.app = app
            self.worker = worker
            self.quitting = False
            self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
            self.item.setVisible_(True)
            button=self.item.button()
            if button is None:
                raise RuntimeError("macOS status item has no button")
            image=NSImage.alloc().initWithContentsOfFile_(str(Path(__file__).with_name("app.ico")))
            if image is not None:
                app.setApplicationIconImage_(image)
                menu_image=image.copy()
                menu_image.setSize_((18,18))
                menu_image.setTemplate_(False)
                button.setImage_(menu_image)
            else:
                fallback=NSImage.imageWithSystemSymbolName_accessibilityDescription_("chart.bar.xaxis","MediaHub") if hasattr(NSImage,"imageWithSystemSymbolName_accessibilityDescription_") else None
                if fallback is not None:
                    fallback.setTemplate_(True)
                    button.setImage_(fallback)
                else:
                    button.setTitle_("M")
            button.setToolTip_("MediaHub")
            logger.info("macOS status item created: visible=%s",self.item.isVisible())
            self.menu = NSMenu.alloc().initWithTitle_("MediaHub")
            self.menu.setAutoenablesItems_(False)
            self.status_line = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("MediaHub · 正在启动", None, "")
            self.status_line.setEnabled_(False)
            self.menu.addItem_(self.status_line)
            self.menu.addItem_(NSMenuItem.separatorItem())
            for label, command in (
                ("打开工作台", "open"), ("启动服务", "start"),
                ("停止服务", "stop"), ("重启服务", "restart"),
                ("", ""), ("启用登录启动", "autostart_on"),
                ("关闭登录启动", "autostart_off"), ("", ""), ("退出 MediaHub", "quit"),
            ):
                if not command:
                    self.menu.addItem_(NSMenuItem.separatorItem())
                    continue
                entry = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "selectAction:", "")
                entry.setTarget_(self)
                entry.setRepresentedObject_(command)
                self.menu.addItem_(entry)
            self.message_line = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("", None, "")
            self.message_line.setEnabled_(False)
            self.message_line.setHidden_(True)
            self.menu.addItem_(self.message_line)
            self.item.setMenu_(self.menu)
            self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
                0.5, self, "drainEvents:", None, True)
            NSRunLoop.mainRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)

        def selectAction_(self, sender):
            if self.quitting:
                return
            command = str(sender.representedObject())
            if self.worker.submit(command):
                if command == "quit":
                    self.quitting = True
                self.status_line.setTitle_("MediaHub · 正在处理")
            else:
                self.message_line.setTitle_("已有操作等待处理")
                self.message_line.setHidden_(False)

        def drainEvents_(self, timer):
            while True:
                try:
                    kind, value = self.worker.events.get_nowait()
                except queue.Empty:
                    return
                if kind == "status":
                    self.status_line.setTitle_("MediaHub · " + value)
                    self.item.button().setToolTip_("MediaHub · " + value)
                elif kind == "message":
                    self.message_line.setTitle_(value[:180])
                    self.message_line.setHidden_(not bool(value))
                    if value and self.quitting:
                        self.quitting = False
                elif kind == "quit":
                    timer.invalidate()
                    NSStatusBar.systemStatusBar().removeStatusItem_(self.item)
                    self.app.stop_(None)
                    # Wake the event loop if it is waiting for another input event.
                    from AppKit import NSEvent, NSEventTypeApplicationDefined
                    event = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                        NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0)
                    self.app.postEvent_atStart_(event, True)
                    return

    with instance_lock(supervisor.root / "data" / "tray"):
        app = NSApplication.sharedApplication()
        if not app.setActivationPolicy_(NSApplicationActivationPolicyAccessory):
            raise RuntimeError("unable to activate macOS accessory application")
        app.finishLaunching()
        controller = MediaHubMenuController.alloc().init()
        controller.configure(app)
        thread = threading.Thread(target=worker.run, name="MediaHubServiceWorker", daemon=True)
        thread.start()
        try:
            logger.info("macOS menu bar event loop started")
            app.run()
        finally:
            controller.timer.invalidate()
            worker.submit("quit")
            thread.join(timeout=40)
