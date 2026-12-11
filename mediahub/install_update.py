"""Offline application of a verified source release, with rollback journal.

Run only when MediaHub and CreatorHub are stopped. User data, upstream checkout,
virtual environments and unknown local files are not replaced.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import re
import subprocess
import sys
import tempfile
import uuid
import zipfile

from .backup import backup
from .instance import instance_lock
from .updates import inspect_archive, get_json, API, ASSET, DOWNLOAD, MAX_SIZE, file_sha256

ROOT = Path(__file__).resolve().parents[1]
TOP_FILES = {"bootstrap.py", "README.md", "requirements-optional.txt", "release-info.json",
             "start.cmd", "start.sh", "setup.cmd", "setup.command", "launch.py", ".gitignore"}
PACKAGE_DIRS = {"mediahub", "tests", "docs"}


def managed_manifest(marker):
    values=marker.get("managed_files",{})
    if not isinstance(values,dict) or len(values)>10000:
        raise ValueError("invalid update file manifest")
    for name,digest in values.items():
        if (not isinstance(name,str) or name=="release-info.json" or not allowed_file(name)
                or not isinstance(digest,str) or not re.fullmatch(r"[0-9a-f]{64}",digest)):
            raise ValueError("invalid update file manifest")
    return values


def obsolete_files(root,new_names):
    # Only files with a known previous release hash are eligible. Unknown and
    # locally edited files survive, including installations predating manifests.
    try:
        old=json.loads(checked(root,"release-info.json").read_text(encoding="utf-8"))
        previous=managed_manifest(old)
    except (OSError,ValueError,TypeError,AttributeError):
        return []
    result=[]
    for name,digest in previous.items():
        if name in new_names:
            continue
        try:
            path=checked(root,name)
            if path.is_file() and sha256(path)==digest:
                result.append(name)
        except (OSError,ValueError):
            continue
    return sorted(result)


def allowed_file(name):
    p = Path(name)
    return (not p.is_absolute() and ".." not in p.parts and
            (name in TOP_FILES or (len(p.parts)>1 and p.parts[0] in PACKAGE_DIRS)))


sha256 = file_sha256

def verify(path):
    if not path.is_file() or path.stat().st_size > MAX_SIZE:
        raise ValueError("update archive is missing or too large")
    inspect_archive(path)
    with zipfile.ZipFile(path) as z:
        marker = json.loads(z.read("release-info.json"))
    tag = marker["tag"]
    if not isinstance(tag,str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?",tag):
        raise ValueError("invalid release tag")
    if not re.fullmatch(r"[0-9a-f]{40}",marker["sha"]):
        raise ValueError("invalid release commit")
    item = get_json(API+"/tags/"+tag)
    if item.get("draft") or item.get("tag_name") != tag or item.get("target_commitish") != marker["sha"]:
        raise ValueError("release metadata mismatch")
    asset = next((a for a in item.get("assets",[]) if a.get("name")==ASSET),None)
    if (not asset or asset.get("browser_download_url") != DOWNLOAD+tag+"/"+ASSET
        or asset.get("size") != path.stat().st_size
        or asset.get("digest") != "sha256:"+sha256(path)):
        raise ValueError("update SHA-256 or size mismatch")
    return marker


def atomic_write(path, data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".update-",delete=False) as f:
        tmp=Path(f.name)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def checked(root,name):
    if not allowed_file(name):
        raise ValueError("invalid application file")
    path=root/name
    for part in (path,*path.parents):
        if part==root:
            break
        if part.is_symlink():
            raise ValueError("application path is a symlink")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("application path escapes root")
    return path


def write_journal(folder,journal):
    atomic_write(folder/"journal.json",json.dumps(journal,ensure_ascii=False,indent=2).encode())


def restore(root, folder):
    journal=json.loads((folder/"journal.json").read_text(encoding="utf-8"))
    if journal["status"] not in {"installing","installed","rolling_back"}:
        raise ValueError("rollback is not available for this record")
    for entry in journal["files"]:
        checked(root,entry["name"])
        if entry["existed"]:
            previous=folder/"previous"/entry["name"]
            if not previous.is_file() or previous.is_symlink() or sha256(previous)!=entry["sha256"]:
                raise ValueError("rollback file checksum mismatch")
    journal["status"]="rolling_back"
    write_journal(folder,journal)
    for entry in reversed(journal["files"]):
        path=checked(root,entry["name"])
        if entry["existed"]:
            previous=folder/"previous"/entry["name"]
            atomic_write(path,previous.read_bytes())
            if os.name!="nt" and "mode" in entry:
                path.chmod(entry["mode"])
        elif path.exists():
            path.unlink()
    journal["status"]="rolled_back"
    write_journal(folder,journal)


def install(root, archive):
    root=root.resolve()
    if (root/".git").exists():
        raise ValueError("Git checkout: use Git to update; automatic replacement is disabled")
    marker=verify(archive)
    data=root/"data"
    parent=data/"rollbacks"
    parent.mkdir(parents=True,exist_ok=True)
    for f in parent.glob("*/journal.json"):
        if json.loads(f.read_text(encoding="utf-8")).get("status") in {"installing","rolling_back"}:
            raise ValueError("incomplete update: roll back before installing again")
    with zipfile.ZipFile(archive) as z:
        names=[i.filename for i in z.infolist() if not i.is_dir() and allowed_file(i.filename)]
        manifest=managed_manifest(marker)
        if "managed_files" in marker:
            if set(manifest)!=set(names)-{"release-info.json"}:
                raise ValueError("update file manifest mismatch")
            if any(hashlib.sha256(z.read(name)).hexdigest()!=digest for name,digest in manifest.items()):
                raise ValueError("update file manifest mismatch")
        removed=obsolete_files(root,set(names)) if "managed_files" in marker else []
        # Validate all destinations before creating a backup or rollback
        # directory. Never partially install a package with a bad path.
        for name in names+removed:
            path=checked(root,name)
            if path.exists() and not path.is_file():
                raise ValueError("application path is not a regular file")
        # The manifest has already been checked against every archive member.
        # Skip identical regular files only; legacy packages still follow the
        # full replacement path. The version marker is always journaled.
        changed=[]
        for name in names:
            path=checked(root,name)
            digest=manifest.get(name)
            same=False
            if digest and path.is_file():
                try:
                    same=sha256(path)==digest
                    if same and os.name!="nt" and name in {"start.sh","setup.command"}:
                        same=stat.S_IMODE(path.stat().st_mode)==0o755
                except OSError:
                    same=False
            if not same:
                changed.append(name)
        backup(data)
        folder=parent/uuid.uuid4().hex
        folder.mkdir()
        journal={"tag":marker["tag"],"status":"preparing","files":[],"created_ns":__import__("time").time_ns()}
        for name in changed+removed:
            path=checked(root,name)
            entry={"name":name,"existed":path.is_file()}
            if path.exists() and not path.is_file():
                raise ValueError("application path is not a regular file")
            if entry["existed"]:
                previous=folder/"previous"/name
                previous.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(path,previous)
                entry["sha256"]=sha256(previous)
                entry["mode"]=stat.S_IMODE(path.stat().st_mode)
            journal["files"].append(entry)
        journal["status"]="installing"
        write_journal(folder,journal)
        try:
            for name in changed:
                destination=checked(root,name)
                atomic_write(destination,z.read(name))
                if name in {"start.sh","setup.command"} and os.name!="nt":
                    destination.chmod(0o755)
            for name in removed:
                checked(root,name).unlink()
            # Unknown/local legacy files are not part of the release and must
            # not prevent installing an otherwise valid managed application.
            python_files=[name for name in names if name.endswith(".py")]
            subprocess.run([sys.executable,"-c",
                            "import json,sys,py_compile; [py_compile.compile(p,doraise=True) for p in json.load(sys.stdin)]"],
                           input=json.dumps(python_files).encode("utf-8"),cwd=root,check=True,timeout=120)
            subprocess.run([sys.executable,"bootstrap.py","--help"],cwd=root,check=True,
                           stdout=subprocess.DEVNULL,timeout=30)
            journal["status"]="installed"
            write_journal(folder,journal)
        except BaseException:
            restore(root,folder)
            raise
    return folder.name


def main():
    parser=argparse.ArgumentParser(description="MediaHub offline updater")
    sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("install")
    p.add_argument("archive",type=Path)
    p.add_argument("--stopped",action="store_true",required=True,
                   help="Confirm MediaHub and upstream services are stopped")
    p=sub.add_parser("rollback")
    p.add_argument("id")
    p.add_argument("--stopped",action="store_true",required=True)
    args=parser.parse_args()
    with instance_lock(ROOT/"data"):
        if args.command=="install":
            print("Installed; rollback ID:",install(ROOT,args.archive.resolve()))
            return
        if not re.fullmatch(r"[0-9a-f]{32}",args.id):
            raise ValueError("invalid rollback ID")
        folder=ROOT/"data"/"rollbacks"/args.id
        if not (folder/"journal.json").is_file():
            raise ValueError("rollback record not found")
        candidates=[]
        for p in (ROOT/"data"/"rollbacks").glob("*/journal.json"):
            j=json.loads(p.read_text(encoding="utf-8"))
            if j.get("status") in {"installed","installing","rolling_back"}:
                candidates.append((j.get("created_ns",p.stat().st_mtime_ns),p.parent.name))
        if not candidates or max(candidates)[1]!=args.id:
            raise ValueError("rollback must target the latest active update")
        restore(ROOT,folder)
        print("Application files restored. Database backups retained.")


if __name__=="__main__":
    main()
