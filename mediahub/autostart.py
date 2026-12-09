"""Install/remove an opt-in per-user login task (no administrator service)."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
LABEL = "com.mediahub.local"
TASK = "MediaHub"


def launch_plist(root: Path, python: str):
    logs = root / "data" / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [python, str(root/"launch.py"), "--tray", "--no-open"],
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        "LimitLoadToSessionType": "Aqua",
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(logs/"autostart.log"),
        "StandardErrorPath": str(logs/"autostart-error.log"),
    }


def install():
    logs = ROOT/"data"/"logs"
    logs.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        path = Path.home()/"Library"/"LaunchAgents"/(LABEL+".plist")
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("wb") as f:
            plistlib.dump(launch_plist(ROOT,sys.executable),f)
        # Registration is for the next login; do not unexpectedly start another instance.
        print("已添加登录启动项，下次登录生效。")
    elif os.name == "nt":
        # Task Scheduler runs in the interactive user's session, not SYSTEM.
        command = subprocess.list2cmdline([sys.executable,str(ROOT/"launch.py"),"--tray","--no-open"])
        subprocess.run(["schtasks","/Create","/TN",TASK,"/TR",command,
                        "/SC","ONLOGON","/IT","/RL","LIMITED","/F"],check=True)
        print("已添加登录启动项，下次登录生效。")
    else:
        raise RuntimeError("仅支持 macOS / Windows")


def remove():
    if sys.platform == "darwin":
        path = Path.home()/"Library"/"LaunchAgents"/(LABEL+".plist")
        path.unlink(missing_ok=True)
    elif os.name == "nt":
        subprocess.run(["schtasks","/Delete","/TN",TASK,"/F"],check=True)
    else:
        raise RuntimeError("仅支持 macOS / Windows")
    print("已移除登录启动项。正在运行的服务不会因此停止。")


def main():
    parser = argparse.ArgumentParser(description="MediaHub login startup manager")
    parser.add_argument("action",choices=["install","remove"])
    args = parser.parse_args()
    (install if args.action=="install" else remove)()


if __name__ == "__main__":
    main()
