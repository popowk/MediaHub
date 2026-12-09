"""Consistent local SQLite backup. Excludes credentials, upstream data and logs."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import uuid

FILES = ("metrics.sqlite", "reports.sqlite", "notifications.sqlite")

def backup(directory: Path):
    directory = Path(directory).resolve()
    root = directory / "backups"
    root.mkdir(parents=True, exist_ok=True)
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    staging = root / (name + ".partial")
    staging.mkdir()
    entries = []
    try:
        for filename in FILES:
            src = directory / filename
            if not src.is_file():
                continue
            if src.is_symlink():
                raise ValueError("backup source must not be a symlink")
            dst = staging / filename
            with closing(sqlite3.connect(src.as_uri()+"?mode=ro",uri=True,timeout=15)) as source:
                with closing(sqlite3.connect(dst)) as target:
                    source.backup(target)
                    if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("backup integrity check failed")
            digest = hashlib.sha256()
            with dst.open("rb") as f:
                for chunk in iter(lambda:f.read(1024*1024),b""):
                    digest.update(chunk)
            entries.append({"file":filename,"size":dst.stat().st_size,"sha256":digest.hexdigest()})
        manifest = {"id":name,"created_at":datetime.now(timezone.utc).isoformat(),
                    "files":entries,"scope":"MediaHub SQLite databases; excludes upstream and OS credentials"}
        (staging/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding="utf-8")
        staging.rename(root/name)
        return manifest
    except Exception:
        shutil.rmtree(staging,ignore_errors=True)
        raise

def list_backups(directory: Path):
    root = Path(directory)/"backups"
    result = []
    for path in sorted(root.glob("*/manifest.json"),reverse=True):
        if path.parent.is_symlink() or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["id"] == path.parent.name:
                result.append(data)
        except (OSError,ValueError,KeyError):
            continue
    return result[:100]
