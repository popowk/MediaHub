#!/bin/bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
HERE="$(cd "$(dirname "$0")" && pwd)"
PAYLOAD="$HERE/../Resources/payload"
DEST="$HOME/Library/Application Support/MediaHub"
mkdir -p "$(dirname "$DEST")"
if [ ! -e "$DEST" ]; then
  TEMP="$(mktemp -d "$(dirname "$DEST")/.mediahub-install.XXXXXX")"
  trap 'rm -rf "$TEMP"' EXIT
  ditto "$PAYLOAD" "$TEMP"
  chmod +x "$TEMP/setup.command" "$TEMP/start.sh"
  mv -n "$TEMP" "$DEST"
fi
if [ ! -f "$DEST/launch.py" ]; then
  osascript -e 'display alert "MediaHub" message "Existing install is incomplete. Please inspect the application data folder before reinstalling."'
  exit 1
fi
mkdir -p "$DEST/data/logs"
cd "$DEST"
PYTHON=""
if [ -x "$DEST/.venv/bin/python" ]; then
  PYTHON="$DEST/.venv/bin/python"
else
  for candidate in python3.12 python3.13 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; raise SystemExit(sys.version_info < (3,10))'; then
      PYTHON="$(command -v "$candidate")"
      break
    fi
  done
fi
if [ -z "$PYTHON" ]; then
  osascript -e 'display alert "MediaHub" message "Python 3.10 or newer is required. Install Python 3.12 and Git, then reopen MediaHub."'
  exit 1
fi
# Finder/LaunchServices starts this accessory application, not Terminal.
# All normal output goes to a local file instead of a console window.
LOG="$DEST/data/logs/desktop-launch.log"
if [ -f "$LOG" ] && [ "$(stat -f%z "$LOG")" -gt 2097152 ]; then
  mv -f "$LOG" "$LOG.1"
fi
# Old installed source does not acquire the new native tray just by replacing
# the bundle. Offer a one-time verified migration, never overwrite user data.
NEEDS_UPDATE="$("$PYTHON" - "$DEST" "$PAYLOAD" <<'PY'
import json, pathlib, re, sys
def version(root):
    try:
        tag=json.loads((pathlib.Path(root)/"release-info.json").read_text())["tag"]
        return tuple(map(int,re.match(r"^v(\d+)\.(\d+)\.(\d+)",tag).groups()))
    except (OSError,ValueError,KeyError,AttributeError,TypeError):
        return (0,0,0)
print("yes" if version(sys.argv[2])>version(sys.argv[1]) else "no")
PY
)"
if [ ! -f "$DEST/mediahub/macos_tray.py" ] || [ "$NEEDS_UPDATE" = "yes" ]; then
  ARCHIVE="$HERE/../Resources/mediahub-source.zip"
  if [ ! -f "$ARCHIVE" ]; then
    osascript -e 'display alert "MediaHub" message "请先更新程序代码，再启动新版菜单栏应用。"' 
    exit 1
  fi
  if ! osascript -e 'display dialog "检测到旧版 MediaHub。请先退出旧版托盘并停止服务。继续将联网校验更新包、备份旧代码和数据库，不会删除账号登录状态。" with title "MediaHub 更新" buttons {"取消", "更新并启动"} default button "更新并启动" cancel button "取消"' >/dev/null 2>&1; then
    exit 0
  fi
  if ! "$PYTHON" - "$ARCHIVE" >>"$LOG" 2>&1 <<'PY'
import socket
import subprocess
import sys
from pathlib import Path
from mediahub.instance import instance_lock

with instance_lock(Path("data")/"tray"):
    for port in (8000,8001):
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1",port)) == 0:
                raise RuntimeError(f"Port {port} is occupied; quit the old MediaHub service first")
    subprocess.run([sys.executable,"-m","mediahub.install_update","install",sys.argv[1],"--stopped"],check=True)
PY
  then
    osascript -e 'display alert "MediaHub 更新失败" message "请确认旧版服务已退出，且 GitHub 可访问。详细原因见 MediaHub/data/logs/desktop-launch.log。"'
    exit 1
  fi
fi
if "$PYTHON" "$DEST/launch.py" --tray </dev/null >>"$LOG" 2>&1; then
  exit 0
else
  CODE=$?
  printf 'MediaHub menu-bar launcher exited with status %s\n' "$CODE" >>"$LOG"
  osascript -e 'display alert "MediaHub 启动失败" message "菜单栏程序未能启动。请查看应用数据目录 data/logs/desktop-launch.log（包含具体错误），不要删除原账号数据。"' || true
  exit "$CODE"
fi
