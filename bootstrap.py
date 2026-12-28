"""Prepare and launch a local, unmodified upstream checkout for personal use."""
from __future__ import annotations

import argparse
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
from mediahub.source_patch import blob_sha, source_file, replace_source

ROOT = Path(__file__).resolve().parent
UPSTREAM = ROOT / ".upstream" / "creatorhub"
SOURCE = "https://github.com/3441293738/creatorhub.git"
# CreatorHub v0.14.1 annotated release.
REVISION = "dc56a6b7226d52cdfe0a86236d263d9863664085"
PREVIOUS_REVISION = "0d8441e22a23be1274afbbefdaadd40221761fb3"
PREVIOUS_DM_SHA = DM_SCOPE_ORIGINAL_SHA = "268a65d0b0c56292ec54999a9cc6e1aca548345f"
# Reviewed pristine and MediaHub-patched v0.13.0 files changed upstream.
MIGRATION_BLOBS = {
    'app/browser/xhs_fetcher.py': ('dadc0345bca8666d0b9892fd07cfc82ad6746d53', '537675afe437aac1087a39c66026d516738aa5f3'),
    'app/platforms/xhs/extract.py': ('8988bf908b52aebde81e3ddc7de307c12a406023', 'aafdd0e5ef6be04356209e1ddb8e6bd7d2bd420c'),
    'app/platforms/xhs/creator_api.py': ('bf38e35fdb6aef0df5b6e830cb007f9825f1d45a', '72a9899d385a09db110f6a513c21bbec187ad33e'),
    'app/services/account_profiles.py': ('530d86cd825bbad44eef4605c3de4038f8161b0e', '52cd237fa2e8df193f43cf6f73eaa0a59d9557da'),
    'app/engine/health_probes.py': ('18f00eba4e6721874bd72a519014756fbb729210', 'd96e5119559d5b38d951380f84092b1ffc438f00'),
    'app/engine/work_sync.py': ('c25446fad2df079c5f9f0ad866d4b1ec44db68b0', '2aa55f0727f13ab5dd70dbd84128e95513711493'),
    'app/browser/manager.py': ('e4e068395993d2f29009dd953f7420b2a59b3d07', 'fe88ff6d28d014c45eca6a73be5b38c3a716c681'),
    'app/api/account_browser.py': ('15a4b16c6fad9a679bb7daaaa9496937eed8cf38', '39c367d667586198e89a5b8f29ae1b7f9635e8f0'),
    'app/engine/monitor.py': ('19d7ab292acf8223617b5160eb8282c87daa0994', '57c41f64422dbab621d82d78ffeee919980c90a6'),
    'app/windowing.py': ('603ce0b77144d17e09b6b3d21ae50d5681b48bd2', '8656ecaaf93ebcfec06c36f0677d065a33e3c922'),
}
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


DM_NICKNAME_OLD = (b"        for old in s.exec(select(DmConversation).where(\n"
    b"                DmConversation.account_id == account_id)).all():\n"
    b"            s.delete(old)\n")
DM_NICKNAME_NEW = (b"        from mediahub.contact_details import preserve_nickname\n"
    b"        previous_conversations = {}\n"
    b"        for old in s.exec(select(DmConversation).where(\n"
    b"                DmConversation.account_id == account_id,\n"
    b"                DmConversation.platform == platform)).all():\n"
    b"            previous_conversations[old.conv_id] = old\n"
    b"            s.delete(old)\n")
DM_NICKNAME_LOOP_OLD = b"        for c in convs:\n            s.add(DmConversation(platform=platform, account_id=account_id,\n"
DM_NICKNAME_LOOP_NEW = (b"        for c in convs:\n"
    b"            c = dict(c)\n"
    b"            c['peer_nickname'] = preserve_nickname(c, previous_conversations.get(c.get('conv_id')))\n"
    b"            s.add(DmConversation(platform=platform, account_id=account_id,\n")



def _indent_dm(raw):
    return b"".join(b"    "+line if line.strip() else line for line in raw.splitlines(keepends=True))

# v0.13 wraps synchronous and queued execution in a common coroutine.
# The upstream scope defect is fixed. Retain the local guarded Channels
# adapter, history and nickname repairs on the new exact source only.
DM_V013_SIGNATURE_OLD = b"async def sync_dm(account_id: int, async_mode: bool = False):"
DM_V013_SIGNATURE_NEW = b"async def sync_dm(account_id: int, async_mode: bool = False, mediahub_channels: bool = False):"
DM_V013_CHANNEL_GATE_OLD = (b'            if platform in {\n'
    b'                "douyin", "rednote", "kuaishou", "shipinhao", "tiktok",\n'
    b'                "instagram", "twitter", "facebook", "youtube",\n'
    b'            }\n            else None')
DM_V013_CHANNEL_GATE_NEW = DM_V013_CHANNEL_GATE_OLD.replace(
    b'}\n            else None', b'} and not (platform == "shipinhao" and mediahub_channels)\n            else None')
DM_V013_CHANNELS_OLD = _indent_dm(DM_CHANNELS_OLD)
DM_V013_CHANNELS_NEW = _indent_dm(DM_CHANNELS_NEW).replace(
    b'if platform == "shipinhao":', b'if platform == "shipinhao" and mediahub_channels:',1).replace(
    b'return {"ok": True, "fetched": 0, "skipped": True}',
    b'return {"ok": True, "fetched": 0, "skipped": True, "reason": err.split(":", 1)[-1]}',1)
DM_V013_NICKNAME_OLD = _indent_dm(DM_NICKNAME_OLD)
DM_V013_NICKNAME_NEW = _indent_dm(DM_NICKNAME_NEW)
DM_V013_NICKNAME_LOOP_OLD = _indent_dm(DM_NICKNAME_LOOP_OLD)
DM_V013_NICKNAME_LOOP_NEW = _indent_dm(DM_NICKNAME_LOOP_NEW)

DM_STREAM_LIMIT_OLD = b"    while len(kept) > _MAX_DM_STREAMS_PER_CLIENT:\n"
DM_STREAM_LIMIT_NEW = (b'    # MediaHub has three bounded background slots; preserve the default browser cap.\n'
    b'    limit = 3 if client_key == "127.0.0.1|MediaHub-Background-DM/1" else _MAX_DM_STREAMS_PER_CLIENT\n'
    b'    while len(kept) > limit:\n')

def current_dm_edits():
    return ((DM_V013_SIGNATURE_OLD,DM_V013_SIGNATURE_NEW),
            (DM_V013_CHANNEL_GATE_OLD,DM_V013_CHANNEL_GATE_NEW),
            (DM_V013_CHANNELS_OLD,DM_V013_CHANNELS_NEW),
            (DM_HISTORY_OLD,DM_HISTORY_NEW),
            (DM_STREAM_LIMIT_OLD,DM_STREAM_LIMIT_NEW),
            (DM_V013_NICKNAME_OLD,DM_V013_NICKNAME_NEW),
            (DM_V013_NICKNAME_LOOP_OLD,DM_V013_NICKNAME_LOOP_NEW))

DM_AUDIENCE_OLD=b"            if existing is None:\n"
DM_AUDIENCE_NEW="""            if platform == "douyin" and m.get("_mh_visibility"):
                # Scope corrections to this account, thread and exact server message.
                if (not self_uid or str(self_uid) != str(parsed.get("self_uid"))
                        or str(self_uid) != str(acc.uid) or m.get("conv_id") != conv_id
                        or not str(mid).isdigit() or (existing is not None and existing.platform != platform)):
                    continue
                if m["_mh_visibility"] == "hidden":
                    if existing is not None:
                        existing.direction = "hidden"
                        s.add(existing)
                    continue
                if m["_mh_visibility"] == "service_end":
                    direction = "system"
                    m = {**m, "text": "智能客服接待结束"}
            if existing is None:
""".encode()

def canonical_current_dm(raw):
    canonical=raw.replace(b"\r\n",b"\n")
    if canonical.count(DM_AUDIENCE_NEW)==1:
        canonical=canonical.replace(DM_AUDIENCE_NEW,DM_AUDIENCE_OLD,1)
    for before,after in reversed(current_dm_edits()):
        if canonical.count(after)==1:
            canonical=canonical.replace(after,before,1)
    return canonical

def repair_current_dm(source, edits):
    target=source_file(source,"app/api/messages.py")
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    lf=raw.replace(b"\r\n",b"\n")
    if blob_sha(canonical_current_dm(raw))!=DM_SCOPE_ORIGINAL_SHA:
        return "skipped_unrecognized_source"
    changed=lf
    for old,new in edits:
        if changed.count(new)==1:
            continue
        if changed.count(old)!=1:
            return "skipped_unrecognized_source"
        changed=changed.replace(old,new,1)
    if changed==lf:
        return "already_fixed"
    if b"\r\n" in raw:
        changed=changed.replace(b"\n",b"\r\n")
    return replace_source(target,raw,changed)

def git(*args: str, cwd: Path = ROOT, capture: bool = False) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return (result.stdout or "").strip()


def canonical_dm_source(raw):
    canonical=raw.replace(b"\r\n",b"\n")
    for before,after in ((DM_CHANNELS_OLD,DM_CHANNELS_NEW),
                         (DM_SCOPE_OLD,DM_SCOPE_NEW),(DM_HISTORY_OLD,DM_HISTORY_NEW),
                         (DM_NICKNAME_OLD,DM_NICKNAME_NEW),(DM_NICKNAME_LOOP_OLD,DM_NICKNAME_LOOP_NEW)):
        if canonical.count(after)==1:
            canonical=canonical.replace(after,before,1)
    return canonical


def backup_upstream_database(source):
    """Retain a private local SQLite snapshot before upstream schema migration."""
    import sqlite3
    import tempfile
    from contextlib import closing
    db=source/"data"/"creatorhub.db"
    if not db.exists():
        return
    if db.is_symlink() or not db.is_file():
        raise RuntimeError("CreatorHub 数据库路径异常，已停止升级")
    directory=source.parent/"migration-backups"
    directory.mkdir(mode=0o700,exist_ok=True)
    if directory.is_symlink():
        raise RuntimeError("CreatorHub 迁移备份目录异常")
    target=directory/(PREVIOUS_REVISION[:12]+"-before-"+REVISION[:12]+".sqlite")
    if target.exists() or target.is_symlink():
        if not target.is_file() or target.is_symlink():
            raise RuntimeError("CreatorHub 迁移备份路径异常")
        # A failed checkout may be retried after the old service collected
        # more data. Keep the original snapshot and take a fresh one.
        import uuid
        target=target.with_name(target.stem+"-"+uuid.uuid4().hex[:12]+target.suffix)
    with tempfile.NamedTemporaryFile(dir=directory,prefix=".migration-",delete=False) as out:
        temporary=Path(out.name)
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as src, closing(sqlite3.connect(temporary)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RuntimeError("CreatorHub 数据库备份校验失败")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def migration_patch_status(relative, raw):
    """Recognize only the previous release's original or known patched blobs."""
    if relative=="app/api/messages.py":
        return blob_sha(canonical_dm_source(raw))==PREVIOUS_DM_SHA
    return blob_sha(raw.replace(b"\r\n",b"\n")) in MIGRATION_BLOBS.get(relative,())


def upgrade_source(source):
    """Upgrade the previous supported revision without force/reset/clean."""
    if git("rev-parse","HEAD",cwd=source,capture=True)!=PREVIOUS_REVISION:
        raise RuntimeError("上游版本未知；保留已有文件，请勿强制覆盖")
    if git("diff","--cached","--name-only",cwd=source,capture=True):
        raise RuntimeError("CreatorHub 存在暂存修改；保留本地文件")
    git("fetch","--no-tags","origin",REVISION,cwd=source)
    # Restore only recognized MediaHub modifications in upstream files that
    # actually change. Unchanged patches survive checkout byte-for-byte.
    changed=set(git("diff","--name-only","HEAD",REVISION,cwd=source,capture=True).splitlines())
    patched={"app/api/messages.py",*MIGRATION_BLOBS}
    originals={}
    for relative in sorted(changed & patched):
        target=source_file(source,relative)
        if target is None:
            raise RuntimeError("CreatorHub 兼容源码路径异常："+relative)
        raw=target.read_bytes()
        if not migration_patch_status(relative,raw):
            raise RuntimeError("CreatorHub 源码存在未知修改；未覆盖："+relative)
        originals[relative]=(target,raw)
    backup_upstream_database(source)
    try:
        if originals:
            git("restore","--source=HEAD","--worktree","--",*originals,cwd=source)
        git("checkout","--no-overwrite-ignore","--detach",REVISION,cwd=source)
    except (OSError,subprocess.CalledProcessError):
        # Git refuses conflicting local changes. If still on the previous
        # revision, restore every recognized patch removed for checkout.
        if git("rev-parse","HEAD",cwd=source,capture=True)==PREVIOUS_REVISION:
            for target,raw in originals.values():
                target.write_bytes(raw)
        raise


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
        upgrade_source(UPSTREAM)
    return UPSTREAM


def repair_dm_messages(source: Path, old: bytes, new: bytes) -> str:
    """Verify the original blob even when other known DM repairs are installed."""
    target=source_file(source,"app/api/messages.py")
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    lf=raw.replace(b"\r\n",b"\n")
    canonical=canonical_dm_source(raw)
    if blob_sha(canonical)!=DM_SCOPE_ORIGINAL_SHA or canonical.count(old)!=1:
        return "skipped_unrecognized_source"
    if lf.count(new)==1:
        return "already_fixed"
    if lf.count(old)!=1:
        return "skipped_unrecognized_source"
    ending=b"\r\n" if b"\r\n" in raw else b"\n"
    updated=raw.replace(old.replace(b"\n",ending),new.replace(b"\n",ending),1)
    if updated==raw:
        return "skipped_unrecognized_source"
    return replace_source(target,raw,updated)


def repair_dm_scope(source: Path) -> str:
    # The upstream v0.13 mode variable fixes the old nonlocal bug.
    return repair_current_dm(source, ())

def repair_dm_history(source: Path) -> str:
    return repair_current_dm(source, ((DM_HISTORY_OLD,DM_HISTORY_NEW),))

def repair_dm_channels(source: Path) -> str:
    return repair_current_dm(source, current_dm_edits()[:3])

def repair_dm_stream_limit(source: Path) -> str:
    return repair_current_dm(source, ((DM_STREAM_LIMIT_OLD,DM_STREAM_LIMIT_NEW),))

def repair_dm_nickname(source: Path) -> str:
    return repair_current_dm(source, current_dm_edits()[-2:])

MAC_WINDOWING_SHA="86cb293d9bad8f5f29c7678ed8087a4f6fb5eca3"
MAC_WINDOWING_SUFFIX=b"""
# MediaHub: restore the prior application after background browser launch on macOS.
if sys.platform == "darwin":
    from mediahub.macos_windowing import foreground_pid, restore_previous_app

    def capture_window_snapshot(class_names):
        return WindowSnapshot(foreground_pid(), frozenset())

    def send_window_to_back(snapshot, class_names, title_hint="", timeout=1.0, *, target_pids=None):
        return restore_previous_app(snapshot.foreground)
"""
# The previous installation may already have patched this same upstream blob.
MAC_WINDOWING_SUFFIX_724=MAC_WINDOWING_SUFFIX.replace(b", *, target_pids=None",b"")


def repair_dm_channels_reply(source: Path) -> str:
    from mediahub.source_patch import transform_staged
    from mediahub.douyin_reply import EDITS
    target=source_file(source,"app/engine/action_jobs.py")
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    channels=[["                elif platform == \"xhs\":\n                    ok, err = await send_dm(","                elif platform == \"shipinhao\":\n                    from mediahub.shipinhao_reply import send_existing\n                    ok, err = await send_existing(self.browser, identity, account_id,\n                        dm_conv_id, target_uid, content,\n                        on_submit=lambda: self._mark_write_submit(AccountActionTask, task_id))\n                elif platform == \"xhs\":\n                    ok, err = await send_dm("]]
    changed,status=transform_staged(raw,"94c9573402116af603aa71b33078b005a84eefb2",
                                    (channels,EDITS),str(target))
    if changed is None:
        return status
    return replace_source(target,raw,changed)


def repair_mac_windowing(source: Path) -> str:
    target=source_file(source,"app/windowing.py")
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    lf=raw.replace(b"\r\n",b"\n")
    suffix=next((v for v in (MAC_WINDOWING_SUFFIX,MAC_WINDOWING_SUFFIX_724) if lf.endswith(v)),b"")
    canonical=lf.removesuffix(suffix)
    sha=blob_sha(canonical)
    if sha!=MAC_WINDOWING_SHA:
        return "skipped_unrecognized_source"
    if suffix==MAC_WINDOWING_SUFFIX:
        return "already_fixed"
    ending=b"\r\n" if b"\r\n" in raw else b"\n"
    updated=(canonical+MAC_WINDOWING_SUFFIX).replace(b"\n",ending)
    return replace_source(target,raw,updated)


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
            with instance_lock(ROOT/"data"):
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
        env["MEDIAHUB_NOTIFICATION_DB"]=str((DEFAULT_STORE.parent/"notifications.sqlite").resolve())
        with instance_lock(DEFAULT_STORE.parent):
            # Dynamic internal loopback listener; only the workbench port is fixed.
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as reserved:
                reserved.bind(("127.0.0.1",args.upstream_port))
                upstream_port=reserved.getsockname()[1]
                if upstream_port==args.analytics_port:
                    raise RuntimeError("internal port conflicts with workbench")
            workbench = Workbench(DEFAULT_DB, DEFAULT_STORE, upstream_port)
            from secrets import token_hex
            from mediahub.xhs_auto_notifications import TOKEN_ENV
            workbench.xhs_auto_token=env[TOKEN_ENV]=token_hex(32)
            from mediahub.exact_comment_reply import TOKEN_ENV
            env[TOKEN_ENV]=workbench.exact_reply_token
            workbench.upstream_status.managed = True
            with network_servers(workbench,args.analytics_port) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                workbench.start_workers()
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
                            workbench.douyin_reply_ready=False
                            source = prepare()
                            # Personal local compatibility repair, after the pinned revision
                            # is verified. No upstream data or user settings are changed.
                            try:
                                result = repair_dm_scope(source)
                                workbench.logger.info("CreatorHub DM scope repair: %s",result)
                                history_result=repair_dm_history(source)
                                workbench.logger.info("CreatorHub DM history repair: %s",history_result)
                                from mediahub.douyin_realtime_patch import repair_history_visibility
                                audience=repair_current_dm(source,((DM_AUDIENCE_OLD,DM_AUDIENCE_NEW),))
                                if audience in ("applied","already_fixed"):
                                    audience=repair_history_visibility(source)
                                workbench.logger.info("CreatorHub Douyin history visibility: %s",audience)
                                channels_result=repair_dm_channels(source)
                                workbench.logger.info("CreatorHub video-channel read adapter: %s",channels_result)
                                stream_limit_result=repair_dm_stream_limit(source)
                                workbench.logger.info("CreatorHub background DM stream limit repair: %s",stream_limit_result)
                                nickname_result=repair_dm_nickname(source)
                                workbench.logger.info("CreatorHub DM nickname retention: %s",nickname_result)
                                from mediahub.xhs_realtime_patch import repair_xhs_realtime
                                xhs_result=repair_xhs_realtime(source)
                                workbench.logger.info("CreatorHub XHS native push repair: %s",xhs_result)
                                from mediahub.douyin_realtime_patch import repair_douyin_realtime,repair_ws
                                douyin_ws_result=repair_ws(source)
                                workbench.logger.info("CreatorHub Douyin websocket status repair: %s",douyin_ws_result)
                                douyin_result=repair_douyin_realtime(source)
                                workbench.logger.info("CreatorHub Douyin realtime repair: %s",douyin_result)
                                from mediahub.xhs_stats_patch import repair_xhs_stats
                                xhs_stats_result=repair_xhs_stats(source)
                                workbench.logger.info("CreatorHub XHS/KS account statistics repair: %s",xhs_stats_result)
                                from mediahub.channels_comment_patch import repair as repair_channels_comments
                                comment_result=repair_channels_comments(source)
                                workbench.logger.info("CreatorHub video-channel comment scope repair: %s",comment_result)
                                from mediahub.interaction_probe import repair as repair_interaction_probe
                                interaction_result=repair_interaction_probe(source)
                                from mediahub.xhs_auto_notifications import repair as repair_xhs_auto
                                xhs_auto_result=repair_xhs_auto(source)
                                from mediahub.diagnostics import runtime_detail
                                from mediahub.updates import current_version
                                runtime_detail(workbench.logger,version=current_version(),revision=REVISION,
                                    patches={"channels_comments":comment_result,"channels_dm":channels_result,
                                             "douyin_receiver":douyin_result,"douyin_ws":douyin_ws_result,
                                             "xhs_creator_fetcher":xhs_stats_result.get("app/browser/xhs_fetcher.py"),
                                             "xhs_account_works":xhs_stats_result.get("app/api/account_works.py"),
                                             "interaction_probe":interaction_result,"xhs_auto_notifications":xhs_auto_result,
                                             "xhs_dm_realtime":xhs_result})
                                from mediahub.exact_comment_reply_patch import repair as repair_exact_reply
                                exact_reply_result=repair_exact_reply(source)
                                workbench.logger.info("CreatorHub exact comment reply adapter: %s",exact_reply_result)
                                reply_result=repair_dm_channels_reply(source)
                                workbench.douyin_reply_ready=reply_result in ("applied","already_fixed")
                                workbench.logger.info("CreatorHub Douyin and Channels reply repair: %s",reply_result)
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
                                from mediahub.xhs_dm_trace import relay as relay_xhs_dm_trace
                                from mediahub.douyin_realtime_patch import relay_contact_trace
                                with child.stdout:
                                    for line in child.stdout:
                                        if relay_xhs_dm_trace(workbench.logger,line) or relay_contact_trace(workbench.logger,line):
                                            continue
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
                    workbench.stop_workers()
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                    server.shutdown()
                    worker.join(timeout=5)
                    workbench.join_workers()
                return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
