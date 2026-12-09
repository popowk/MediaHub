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
import re
import time
import os
import tempfile

FILES = ("metrics.sqlite", "reports.sqlite", "notifications.sqlite")
BACKUP_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")

def backup(directory: Path, automatic=False):
    directory = Path(directory).resolve()
    root = directory / "backups"
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("invalid backup directory")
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
                    "files":entries,"automatic":bool(automatic),"scope":"MediaHub SQLite databases; excludes upstream and OS credentials"}
        (staging/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding="utf-8")
        staging.rename(root/name)
        return manifest
    except Exception:
        shutil.rmtree(staging,ignore_errors=True)
        raise

def list_backups(directory: Path, limit=100):
    root = Path(directory)/"backups"
    result = []
    if root.is_symlink():
        return result
    for path in sorted(root.glob("*/manifest.json"),reverse=True):
        if not BACKUP_ID.fullmatch(path.parent.name) or path.parent.is_symlink() or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data,dict) and data.get("id")==path.parent.name and isinstance(data.get("files"),list) and all(isinstance(entry,dict) and entry.get("file") in FILES for entry in data["files"]):
                result.append(data)
        except (OSError,ValueError,KeyError,TypeError):
            continue
    def order(item):
        try:
            when=datetime.fromisoformat(item["created_at"])
            if when.tzinfo is None:
                when=when.replace(tzinfo=timezone.utc)
        except (KeyError,TypeError,ValueError):
            try:
                when=datetime.strptime(item["id"][:16],"%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                when=datetime.min.replace(tzinfo=timezone.utc)
        return when,item["id"]
    result.sort(key=order,reverse=True)
    return result[:limit] if limit is not None else result

def delete_backup(directory,ident):
    """Delete a known snapshot only; never follow links or unknown files."""
    if not isinstance(ident,str) or not BACKUP_ID.fullmatch(ident):
        raise ValueError("invalid backup ID")
    root=Path(directory)/"backups"
    folder=root/ident
    if root.is_symlink() or folder.is_symlink() or not folder.is_dir():
        raise ValueError("invalid backup directory")
    manifest_path=folder/"manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("invalid backup manifest")
    manifest=json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest,dict) or manifest.get("id")!=ident or not isinstance(manifest.get("files"),list):
        raise ValueError("invalid backup manifest")
    entries=manifest["files"]
    if any(not isinstance(e,dict) or e.get("file") not in FILES for e in entries):
        raise ValueError("invalid backup manifest")
    expected={"manifest.json",*(e["file"] for e in entries)}
    for path in folder.iterdir():
        if path.name not in expected or path.is_symlink() or not path.is_file():
            raise ValueError("unsafe backup contents")
    shutil.rmtree(folder)
    return ident

def cleanup_backups(directory, ident=None):
    snapshots=list_backups(directory,limit=None)
    if ident is not None:
        if not isinstance(ident,str) or not any(b["id"]==ident for b in snapshots):
            raise ValueError("invalid backup ID")
        if snapshots[0]["id"]==ident:
            raise ValueError("keep newest backup")
        targets=[ident]
    else:
        targets=[b["id"] for b in snapshots[3:]]
    removed=[]
    skipped=[]
    for target in targets:
        try:
            removed.append(delete_backup(directory,target))
        except (OSError,ValueError):
            if ident is not None:
                raise
            skipped.append(target)
    return {"removed":removed,"skipped":skipped,"remaining":len(list_backups(directory,limit=None))}

def file_digest(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):
            h.update(chunk)
    return h.hexdigest()


def verified_backup(directory, ident):
    if not isinstance(ident,str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}",ident):
        raise ValueError("invalid backup ID")
    root=Path(directory)/"backups"
    folder=root/ident
    if root.is_symlink() or folder.is_symlink() or (folder/"manifest.json").is_symlink():
        raise ValueError("invalid backup directory")
    manifest=json.loads((folder/"manifest.json").read_text(encoding="utf-8"))
    if manifest.get("id")!=ident or not isinstance(manifest.get("files"),list):
        raise ValueError("invalid backup manifest")
    files={}
    for entry in manifest["files"]:
        name=entry.get("file")
        if name not in FILES or name in files:
            raise ValueError("invalid backup manifest")
        path=folder/name
        if not path.is_file() or path.is_symlink() or path.stat().st_size!=entry.get("size") or file_digest(path)!=entry.get("sha256"):
            raise ValueError("backup checksum mismatch")
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise ValueError("backup integrity check failed")
        files[name]=path
    return files


def copy_database(source,destination):
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as src:
        with closing(sqlite3.connect(destination,timeout=15)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise ValueError("backup integrity check failed")


def restore(directory, ident):
    """Call only under instance lock with services stopped; never rewind DM delivery."""
    directory=Path(directory).resolve()
    files=verified_backup(directory,ident)
    names=[name for name in ("metrics.sqlite","reports.sqlite") if name in files]
    if not names:
        raise ValueError("backup has no restorable databases")
    for name in names:
        target=directory/name
        if not target.is_file() or target.is_symlink():
            raise ValueError("restore destination missing or unsafe")
    before=backup(directory)
    previous=verified_backup(directory,before["id"])
    try:
        for name in names:
            copy_database(files[name],directory/name)
    except BaseException:
        for name in names:
            copy_database(previous[name],directory/name)
        raise
    return {"restored":names,"source":ident,"before_restore":before["id"]}


class BackupSchedule:
    def __init__(self,directory):
        self.directory=Path(directory)
        self.path=self.directory/"backup-schedule.json"

    def read(self):
        try:
            value=json.loads(self.path.read_text(encoding="utf-8"))
            return {"enabled":value.get("enabled") is True,"last":float(value.get("last",0))}
        except (OSError,ValueError,TypeError):
            return {"enabled":False,"last":0.0}

    def write(self,value):
        self.directory.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.directory,delete=False,mode="w",encoding="utf-8") as f:
            temporary=Path(f.name)
            json.dump(value,f)
            f.flush()
            os.fsync(f.fileno())
        try:
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def set_enabled(self,enabled):
        if type(enabled) is not bool:
            raise ValueError("invalid backup schedule")
        state=self.read()
        state["enabled"]=enabled
        self.write(state)
        return state

    def tick(self,now=None,protected=None):
        now=time.time() if now is None else now
        state=self.read()
        if not state["enabled"] or now-state["last"]<86400:
            return None
        result=backup(self.directory,automatic=True)
        state["last"]=now
        self.write(state)
        # Prune only completed automatic snapshots with valid, known directory IDs.
        automatic=[x for x in list_backups(self.directory,limit=None) if x.get("automatic") is True]
        for old in automatic[14:]:
            ident=old["id"]
            if ident!=protected and BACKUP_ID.fullmatch(ident):
                delete_backup(self.directory,ident)
        return result


def main():
    import argparse
    from .instance import instance_lock
    parser=argparse.ArgumentParser(description="MediaHub offline database restore")
    parser.add_argument("restore",choices=["restore"])
    parser.add_argument("id")
    parser.add_argument("--stopped",action="store_true",required=True)
    args=parser.parse_args()
    directory=Path(__file__).resolve().parents[1]/"data"
    with instance_lock(directory):
        print(json.dumps(restore(directory,args.id),ensure_ascii=False))


if __name__=="__main__":
    main()
