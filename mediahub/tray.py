"""Optional native menu-bar / tray controller. The browser is not the service."""
from __future__ import annotations

import argparse
import sys
import threading
import time
import traceback

from .supervisor import Supervisor, open_workbench
from .instance import instance_lock
from .autostart import install as install_autostart, remove as remove_autostart

def run(no_open=False):
    if sys.platform == "darwin":
        from .macos_tray import run as run_macos
        return run_macos(no_open)
    import pystray
    from PIL import Image, ImageDraw
    supervisor=Supervisor()
    image=Image.new("RGBA",(64,64),(0,0,0,0))
    draw=ImageDraw.Draw(image)
    draw.rounded_rectangle((5,5,59,59),radius=12,fill="#2867d5")
    draw.line([(16,42),(16,22),(32,37),(48,22),(48,42)],fill="white",width=5,joint="curve")
    stop_event=threading.Event()
    action_lock=threading.Lock()

    def notify(icon, message):
        try:
            icon.notify(message,"MediaHub")
        except Exception:
            pass

    def action(fn):
        def handler(icon,item):
            if not action_lock.acquire(blocking=False):
                notify(icon,"已有操作正在执行")
                return
            def task():
                try:
                    fn()
                except Exception as exc:
                    notify(icon, f"{type(exc).__name__}: {exc}")
                finally:
                    action_lock.release()
                    icon.update_menu()
            threading.Thread(target=task,daemon=True).start()
        return handler

    def loop(icon):
        while not stop_event.wait(2):
            try:
                supervisor.tick()
                state=supervisor.status()
                icon.title="MediaHub · "+(("网页无响应" if state.get("health_failures",0)>=3 else "运行中") if state["running"] else "等待重试" if state["wanted"] else "已停止")
            except Exception as exc:
                notify(icon,f"{type(exc).__name__}: {exc}")

    def initialize(icon):
        try:
            supervisor.start()
        except Exception as exc:
            notify(icon,f"{type(exc).__name__}: {exc}")
        icon.visible=True
        if not no_open:
            try:
                open_workbench()
            except Exception as exc:
                notify(icon, f"{type(exc).__name__}: {exc}")
        threading.Thread(target=loop,args=(icon,),daemon=True).start()

    def quit_(icon,item):
        if not action_lock.acquire(blocking=False):
            notify(icon,"请等待当前操作完成")
            return
        try:
            supervisor.stop()
            stop_event.set()
            icon.stop()
        except Exception as exc:
            notify(icon,f"{type(exc).__name__}: {exc}")
        finally:
            action_lock.release()

    menu=pystray.Menu(
        pystray.MenuItem("打开工作台",action(open_workbench),default=True),
        pystray.MenuItem("启动服务",action(supervisor.start)),
        pystray.MenuItem("停止服务",action(supervisor.stop)),
        pystray.MenuItem("重启服务",action(supervisor.restart)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("启用登录启动",action(install_autostart)),
        pystray.MenuItem("关闭登录启动",action(remove_autostart)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出",quit_),
    )
    with instance_lock(supervisor.root/"data"/"tray"):
        icon=pystray.Icon("MediaHub",image,"MediaHub",menu)
        try:
            icon.run(setup=initialize)
        finally:
            stop_event.set()
            supervisor.stop()

def main():
    parser=argparse.ArgumentParser(description="MediaHub tray controller")
    parser.add_argument("--no-open", action="store_true")
    args=parser.parse_args()
    run(args.no_open)

if __name__=="__main__":
    main()
