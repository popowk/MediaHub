"""Prepare and launch a local, unmodified upstream checkout for personal use."""
from __future__ import annotations

import argparse
import json
import shutil
import signal
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from mediahub.instance import instance_lock

ROOT = Path(__file__).resolve().parent
UPSTREAM = ROOT / ".upstream" / "creatorhub"
SOURCE = "https://github.com/3441293738/creatorhub.git"
REVISION = "91e08f32c4b4d5d728e00ef0984d5fac58003f30"


def git(*args: str, cwd: Path = ROOT, capture: bool = False) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return (result.stdout or "").strip()


def prepare() -> Path:
    if not shutil.which("git"):
        raise RuntimeError("请先安装 Git")
    if not UPSTREAM.exists():
        UPSTREAM.parent.mkdir(parents=True, exist_ok=True)
        stage = UPSTREAM.with_name("creatorhub.partial")
        if stage.exists():
            raise RuntimeError(f"存在未完成的下载目录，请检查后手动移除：{stage}")
        git("clone", "--no-checkout", SOURCE, str(stage))
        git("checkout", "--detach", REVISION, cwd=stage)
        if not (stage / "LICENSE").is_file():
            raise RuntimeError("上游许可证缺失，已停止")
        stage.rename(UPSTREAM)
    if not (UPSTREAM / ".git").is_dir() or not (UPSTREAM / "LICENSE").is_file():
        raise RuntimeError("上游目录不完整，已停止")
    if git("remote", "get-url", "origin", cwd=UPSTREAM, capture=True) != SOURCE:
        raise RuntimeError("上游来源不匹配")
    if git("rev-parse", "HEAD", cwd=UPSTREAM, capture=True) != REVISION:
        raise RuntimeError("上游版本已变化；请勿覆盖已有数据或本地修改")
    return UPSTREAM


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if hasattr(signal, "SIGBREAK"):
        def interrupt(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGBREAK, interrupt)
    parser = argparse.ArgumentParser(description="MediaHub 本地开发版启动器")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--analytics-port", type=int, default=8001)
    args = parser.parse_args()
    if not all(1 <= p <= 65535 for p in (args.port, args.analytics_port)) or args.port == args.analytics_port:
        parser.error("两个端口必须不同，范围：1–65535")
    if sys.version_info < (3, 10):
        parser.error("需要 Python 3.10+")
    try:
        source = prepare()
        print(json.dumps({"upstream": SOURCE, "revision": REVISION,
                          "directory": str(source)}, ensure_ascii=False), flush=True)
        if args.prepare_only:
            return 0
        cmd = [sys.executable, str(source / "creatorhub.py"),
               "start", "--host", "127.0.0.1", "--port", str(args.port), "--skip-node"]
        from mediahub.web import Workbench, create_server
        from mediahub.access import Access
        from mediahub.upstream import DEFAULT_DB, DEFAULT_STORE
        cmd.append("--no-open")
        with instance_lock(DEFAULT_STORE.parent):
            workbench = Workbench(DEFAULT_DB, DEFAULT_STORE, args.port)
            access = Access.from_env()
            with create_server(workbench, args.analytics_port, access) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                workbench.worker.start()
                workbench.report_worker.start()
                url = access.origin(args.analytics_port)
                print(f"MediaHub: {url}", flush=True)
                if not args.no_open:
                    webbrowser.open(url)
                try:
                    return subprocess.call(cmd, cwd=source)
                finally:
                    workbench.stop_event.set()
                    server.shutdown()
                    worker.join(timeout=5)
                    workbench.worker.join(timeout=3)
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
