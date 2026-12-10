"""Prepare and launch a local, unmodified upstream checkout for personal use."""
from __future__ import annotations

import argparse
import hashlib
import tempfile
import json
import os
import socket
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
DM_SCOPE_ORIGINAL_SHA = "d06fa0d102fc6c1c9ef80d3870897b24ebb88bc2"
DM_SCOPE_OLD = b"    async def _fetch_conversations():\n        nonlocal source\n"
DM_SCOPE_NEW = b"    async def _fetch_conversations():\n        nonlocal source, effective_mode\n"
DM_HISTORY_OLD = (b'        if msgs and platform != "xhs":\n'
                  b"            for old in s.exec(select(DmMessage).where(\n"
                  b"                    DmMessage.account_id == account_id,\n"
                  b"                    DmMessage.conv_id == conv_id)).all():\n"
                  b"                s.delete(old)\n")
DM_HISTORY_NEW = (b'        if msgs and platform not in ("xhs", "douyin"):\n'
                  b"            for old in s.exec(select(DmMessage).where(\n"
                  b"                    DmMessage.account_id == account_id,\n"
                  b"                    DmMessage.conv_id == conv_id)).all():\n"
                  b"                s.delete(old)\n"
                  b'        elif msgs and platform == "douyin":\n'
                  b"            for old in s.exec(select(DmMessage).where(\n"
                  b"                    DmMessage.account_id == account_id,\n"
                  b'                    DmMessage.platform == platform,\n'
                  b"                    DmMessage.conv_id == conv_id,\n"
                  b'                    DmMessage.msg_id.like("last:%"))).all():\n'
                  b"                s.delete(old)\n")

DM_CHANNELS_OLD = b'    if platform == "xhs":\n        result = await app_runtime.engine.poll_xhs_dm_now(account_id)\n'
DM_CHANNELS_NEW = (b'    if platform == "shipinhao":\n'
    b'        from mediahub.shipinhao_dm import collect, persist, ReadError\n'
    b'        async def _read_channels():\n'
    b'            return await collect(app_runtime.browser, identity)\n'
    b'        threads, err = await app_runtime.engine.guarded_read_pair(\n'
    b'            account_id, OperationKind.READ_HEAVY, f"dm:{account_id}",\n'
    b'            _read_channels, empty_result=[])\n'
    b'        if err.startswith("risk_deferred:"):\n'
    b'            return {"ok": True, "fetched": 0, "skipped": True}\n'
    b'        if err:\n'
    b'            raise HTTPException(400, err)\n'
    b'        try:\n'
    b'            return persist(account_id, threads)\n'
    b'        except ReadError as exc:\n'
    b'            raise HTTPException(400, str(exc)) from None\n'
    + DM_CHANNELS_OLD)


def without_channels_patch(data):
    return data.replace(DM_CHANNELS_NEW,DM_CHANNELS_OLD,1) if data.count(DM_CHANNELS_NEW)==1 else data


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


def repair_dm_scope(source: Path) -> str:
    """Correct a verified local upstream Python scoping defect only.

    Do not distribute upstream source, modify its repository, or overwrite
    unrelated local edits. Accept LF and Windows CRLF checkouts.
    """
    target = source / "app" / "api" / "messages.py"
    original_sha = DM_SCOPE_ORIGINAL_SHA
    if target.is_symlink() or not target.is_file() or target.resolve() != source.resolve() / "app" / "api" / "messages.py":
        return "skipped_missing_or_unsafe"
    raw = target.read_bytes()
    lf = raw.replace(b"\r\n", b"\n")
    old, new = DM_SCOPE_OLD, DM_SCOPE_NEW

    def blob_sha(data):
        return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()

    canonical=without_channels_patch(lf)
    canonical=canonical.replace(DM_HISTORY_NEW,DM_HISTORY_OLD,1) if canonical.count(DM_HISTORY_NEW)==1 else canonical
    if canonical.count(new) == 1 and blob_sha(canonical.replace(new,old,1)) == original_sha:
        return "already_fixed"
    if blob_sha(canonical) != original_sha or lf.count(old) != 1:
        return "skipped_unrecognized_source"
    line_end = b"\r\n" if b"\r\n" in raw else b"\n"
    updated = raw.replace(old.replace(b"\n",line_end),new.replace(b"\n",line_end),1)
    if updated == raw:
        return "skipped_unrecognized_source"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent,prefix=".mediahub-dm-",delete=False) as output:
            temporary=Path(output.name)
            output.write(updated)
        temporary.chmod(target.stat().st_mode & 0o777)
        if target.read_bytes() != raw:
            return "skipped_changed_source"
        os.replace(temporary,target)
        return "applied"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

def repair_dm_history(source: Path) -> str:
    """Preserve real Douyin message IDs on history refresh; leave other platforms unchanged."""
    target=source / "app" / "api" / "messages.py"
    if target.is_symlink() or not target.is_file() or target.resolve()!=source.resolve() / "app" / "api" / "messages.py":
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    lf=raw.replace(b"\r\n",b"\n")
    canonical=without_channels_patch(lf)
    canonical=canonical.replace(DM_SCOPE_NEW,DM_SCOPE_OLD,1) if canonical.count(DM_SCOPE_NEW)==1 else canonical
    fixed=canonical.count(DM_HISTORY_NEW)==1
    if fixed:
        canonical=canonical.replace(DM_HISTORY_NEW,DM_HISTORY_OLD,1)
    sha=hashlib.sha1(b"blob "+str(len(canonical)).encode("ascii")+b"\0"+canonical).hexdigest()
    if sha!=DM_SCOPE_ORIGINAL_SHA or canonical.count(DM_HISTORY_OLD)!=1:
        return "skipped_unrecognized_source"
    if fixed:
        return "already_fixed"
    ending=b"\r\n" if b"\r\n" in raw else b"\n"
    updated=raw.replace(DM_HISTORY_OLD.replace(b"\n",ending),DM_HISTORY_NEW.replace(b"\n",ending),1)
    if updated==raw:
        return "skipped_unrecognized_source"
    compile(updated,str(target),"exec")
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent,prefix=".mediahub-history-",delete=False) as output:
            temporary=Path(output.name)
            output.write(updated)
        temporary.chmod(target.stat().st_mode & 0o777)
        if target.read_bytes()!=raw:
            return "skipped_changed_source"
        os.replace(temporary,target)
        return "applied"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

def repair_dm_channels(source: Path) -> str:
    """Enable only the verified local read-only video-channel adapter."""
    target=source / "app" / "api" / "messages.py"
    if target.is_symlink() or not target.is_file() or target.resolve()!=source.resolve() / "app" / "api" / "messages.py":
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    lf=raw.replace(b"\r\n",b"\n")
    fixed=lf.count(DM_CHANNELS_NEW)==1
    canonical=without_channels_patch(lf)
    for old,new in ((DM_SCOPE_OLD,DM_SCOPE_NEW),(DM_HISTORY_OLD,DM_HISTORY_NEW)):
        if canonical.count(new)==1:
            canonical=canonical.replace(new,old,1)
    sha=hashlib.sha1(b"blob "+str(len(canonical)).encode("ascii")+b"\0"+canonical).hexdigest()
    if sha!=DM_SCOPE_ORIGINAL_SHA or canonical.count(DM_CHANNELS_OLD)!=1:
        return "skipped_unrecognized_source"
    if fixed:
        return "already_fixed"
    ending=b"\r\n" if b"\r\n" in raw else b"\n"
    updated=raw.replace(DM_CHANNELS_OLD.replace(b"\n",ending),DM_CHANNELS_NEW.replace(b"\n",ending),1)
    if updated==raw:
        return "skipped_unrecognized_source"
    compile(updated,str(target),"exec")
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent,prefix=".mediahub-channels-",delete=False) as output:
            temporary=Path(output.name)
            output.write(updated)
        temporary.chmod(target.stat().st_mode & 0o777)
        if target.read_bytes()!=raw:
            return "skipped_changed_source"
        os.replace(temporary,target)
        return "applied"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

MAC_WINDOWING_SHA="603ce0b77144d17e09b6b3d21ae50d5681b48bd2"
MAC_WINDOWING_SUFFIX=b"""
# MediaHub: restore the prior application after background browser launch on macOS.
if sys.platform == "darwin":
    from mediahub.macos_windowing import foreground_pid, restore_previous_app

    def capture_window_snapshot(class_names):
        return WindowSnapshot(foreground_pid(), frozenset())

    def send_window_to_back(snapshot, class_names, title_hint="", timeout=1.0):
        return restore_previous_app(snapshot.foreground)
"""


def repair_dm_channels_reply(source: Path) -> str:
    from mediahub.xhs_realtime_patch import transform
    target=source.resolve() / "app" / "engine" / "action_jobs.py"
    if target.is_symlink() or not target.is_file() or target.resolve()!=target:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw,"94c9573402116af603aa71b33078b005a84eefb2",[["                elif platform == \"xhs\":\n                    ok, err = await send_dm(","                elif platform == \"shipinhao\":\n                    from mediahub.shipinhao_reply import send_existing\n                    ok, err = await send_existing(self.browser, identity, account_id,\n                        dm_conv_id, target_uid, content,\n                        on_submit=lambda: self._mark_write_submit(AccountActionTask, task_id))\n                elif platform == \"xhs\":\n                    ok, err = await send_dm("]])
    if changed is None:
        return status
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent,prefix=".mediahub-channels-reply-",delete=False) as out:
            temporary=Path(out.name)
            out.write(changed)
        temporary.chmod(target.stat().st_mode & 0o777)
        if target.read_bytes()!=raw:
            return "skipped_changed_source"
        os.replace(temporary,target)
        return "applied"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def repair_mac_windowing(source: Path) -> str:
    target=source/"app"/"windowing.py"
    if target.is_symlink() or not target.is_file() or target.resolve()!=source.resolve()/"app"/"windowing.py":
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    lf=raw.replace(b"\r\n",b"\n")
    fixed=lf.endswith(MAC_WINDOWING_SUFFIX)
    canonical=lf[:-len(MAC_WINDOWING_SUFFIX)] if fixed else lf
    sha=hashlib.sha1(b"blob "+str(len(canonical)).encode("ascii")+b"\0"+canonical).hexdigest()
    if sha!=MAC_WINDOWING_SHA:
        return "skipped_unrecognized_source"
    if fixed:
        return "already_fixed"
    ending=b"\r\n" if b"\r\n" in raw else b"\n"
    updated=raw+MAC_WINDOWING_SUFFIX.replace(b"\n",ending)
    compile(updated,str(target),"exec")
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent,prefix=".mediahub-windowing-",delete=False) as output:
            temporary=Path(output.name)
            output.write(updated)
        temporary.chmod(target.stat().st_mode & 0o777)
        if target.read_bytes()!=raw:
            return "skipped_changed_source"
        os.replace(temporary,target)
        return "applied"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
    parser.add_argument("--port", "--analytics-port", dest="analytics_port", type=int, default=8001, help="统一网页端口")
    parser.add_argument("--upstream-port", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.analytics_port <= 65535 or not 0 <= args.upstream_port <= 65535 or args.upstream_port==args.analytics_port:
        parser.error("网页端口范围：1–65535")
    if sys.version_info < (3, 10):
        parser.error("需要 Python 3.10+")
    try:
        if args.prepare_only:
            prepare()
            return 0
        from mediahub.web import Workbench
        from mediahub.network import network_servers
        from mediahub.upstream import DEFAULT_DB, DEFAULT_STORE
        # Ignore inherited config-path overrides; keep the checked-out service and DB aligned.
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        env.pop("MEDIAHUB_SUPERVISOR_TOKEN", None)
        env.pop("DY_CONFIG_PATH", None)
        # The pinned local patch imports our adapter from the MediaHub package.
        env["PYTHONPATH"]=str(ROOT)
        with instance_lock(DEFAULT_STORE.parent):
            # Dynamic internal loopback listener; only the workbench port is fixed.
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as reserved:
                reserved.bind(("127.0.0.1",args.upstream_port))
                upstream_port=reserved.getsockname()[1]
                if upstream_port==args.analytics_port:
                    raise RuntimeError("internal port conflicts with workbench")
            workbench = Workbench(DEFAULT_DB, DEFAULT_STORE, upstream_port)
            workbench.upstream_status.managed = True
            with network_servers(workbench,args.analytics_port) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                workbench.worker.start()
                workbench.report_worker.start()
                workbench.notify_worker.start()
                url = f"http://127.0.0.1:{server.server_address[1]}"
                if workbench.network.active["enabled"]:
                    print("LAN: "+workbench.network.active["url"],flush=True)
                print(f"MediaHub: {url}; PID={os.getpid()}; CreatorHub loopback port={upstream_port}", flush=True)
                if not args.no_open:
                    webbrowser.open(url)
                proc = None
                reader = None
                state = workbench.upstream_status
                try:
                    while not workbench.stop_event.is_set():
                        state.retry.clear()
                        state.exited = False
                        state.set("starting", "正在检查 CreatorHub 源码；首次运行需要联网下载")
                        stage = "准备源码"
                        try:
                            source = prepare()
                            # Personal local compatibility repair, after the pinned revision
                            # is verified. No upstream data or user settings are changed.
                            try:
                                result = repair_dm_scope(source)
                                workbench.logger.info("CreatorHub DM scope repair: %s",result)
                                history_result=repair_dm_history(source)
                                workbench.logger.info("CreatorHub DM history repair: %s",history_result)
                                channels_result=repair_dm_channels(source)
                                workbench.logger.info("CreatorHub video-channel read adapter: %s",channels_result)
                                from mediahub.xhs_realtime_patch import repair_xhs_realtime
                                xhs_result=repair_xhs_realtime(source)
                                workbench.logger.info("CreatorHub XHS native push repair: %s",xhs_result)
                                reply_result=repair_dm_channels_reply(source)
                                workbench.logger.info("CreatorHub video-channel reply repair: %s",reply_result)
                                if sys.platform=="darwin":
                                    windowing_result=repair_mac_windowing(source)
                                    workbench.logger.info("CreatorHub macOS background window repair: %s",windowing_result)
                            except OSError as exc:
                                from mediahub.diagnostics import record
                                record(workbench.logger,exc,"CreatorHub","私信兼容修复")
                            print(json.dumps({"upstream": SOURCE, "revision": REVISION,
                                              "directory": str(source)}, ensure_ascii=False), flush=True)
                            cmd = [sys.executable, str(source / "creatorhub.py"), "start",
                                   "--host", "127.0.0.1", "--port", str(upstream_port),
                                   "--skip-node", "--no-open"]
                            stage = "创建进程"
                            state.set("starting", "正在启动 CreatorHub；首次运行可能需要安装依赖和浏览器")
                            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                                sock.settimeout(0.5)
                                if sock.connect_ex(("127.0.0.1", upstream_port)) == 0:
                                    raise RuntimeError("CreatorHub port already occupied")
                            proc = subprocess.Popen(cmd, cwd=source, env=env,
                                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                    text=True, encoding="utf-8", errors="replace",
                                                    bufsize=1)
                            def read_output(child):
                                with child.stdout:
                                    for line in child.stdout:
                                        print(line.rstrip(), flush=True)
                                        state.output(line)
                            reader = threading.Thread(target=read_output, args=(proc,), daemon=True)
                            reader.start()
                            while proc.poll() is None:
                                if not worker.is_alive():
                                    workbench.logger.error("Public HTTP listener stopped; exiting for supervisor recovery")
                                    return 1
                                try:
                                    proc.wait(timeout=2)
                                except subprocess.TimeoutExpired:
                                    pass
                            code = proc.returncode
                            reader.join(timeout=3)
                            if state.phase != "failed":
                                state.set("failed", "CreatorHub 后台已退出，请检查启动日志", code)
                            else:
                                state.set("failed", state.message, code)
                        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
                            from mediahub.diagnostics import record, display
                            detail = record(workbench.logger, exc, "CreatorHub", "启动后台", stage=stage)
                            state.set("failed", display(detail))
                        state.exited = True
                        workbench.logger.error("CreatorHub startup/exit: %s port=%s exit=%s", state.message, upstream_port, state.exit_code)
                        # Keep the workbench available for diagnostics and explicit retry.
                        while not workbench.stop_event.is_set() and not state.retry.wait(1):
                            if not worker.is_alive():
                                workbench.logger.error("Public HTTP listener stopped while waiting for upstream; exiting for supervisor recovery")
                                return 1
                finally:
                    workbench.stop_event.set()
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                    server.shutdown()
                    worker.join(timeout=5)
                    workbench.worker.join(timeout=3)
                    workbench.report_worker.join(timeout=3)
                    workbench.notify_worker.join(timeout=3)
                return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
