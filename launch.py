"""First-run installer and launcher for a local MediaHub source package."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

from mediahub.instance import instance_lock

ROOT = Path(__file__).resolve().parent


def python_path(root):
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def fingerprint(root):
    return hashlib.sha256((root/"requirements-optional.txt").read_bytes() +
                          f"\n{sys.version_info.major}.{sys.version_info.minor}".encode()).hexdigest()


def setup(root, force=False):
    if sys.version_info < (3,10):
        raise RuntimeError("Python 3.10+ is required")
    if not shutil.which("git"):
        raise RuntimeError("Git is required to download CreatorHub from its original repository")
    env_python = python_path(root)
    marker = root/".venv"/".mediahub-install.json"
    with instance_lock(root/"data"/"setup"):
        created=not env_python.exists()
        if created:
            print("Creating MediaHub virtual environment...",flush=True)
            venv.EnvBuilder(with_pip=True).create(root/".venv")
        signature = fingerprint(root)
        current = False
        if not created and marker.exists() and not force:
            try:
                saved=json.loads(marker.read_text(encoding="utf-8"))
                current=isinstance(saved,dict) and saved.get("fingerprint")==signature
            except (OSError,ValueError):
                pass
        repair_metadata=False
        phone_probe="from mediahub.contact_details import require_phone_metadata; require_phone_metadata()"
        if current:
            try:
                subprocess.run([str(env_python),"-c",phone_probe],cwd=root,check=True)
            except subprocess.CalledProcessError:
                current=False
                repair_metadata=True
                print("Repairing missing phone attribution metadata...",flush=True)
        if not current:
            print("Installing MediaHub dependencies (Office, credential store and phone attribution)...",flush=True)
            subprocess.run([str(env_python),"-m","pip","install","--disable-pip-version-check",
                            "--timeout","30","--retries","3",*(["--force-reinstall"] if repair_metadata else []),
                            "-r",str(root/"requirements-optional.txt")],
                           cwd=root,check=True)
            smoke = "import keyring, openpyxl, docx, PIL; " + ("import AppKit, Foundation, objc" if sys.platform=="darwin" else "import pystray" if os.name=="nt" else "")
            subprocess.run([str(env_python),"-c",smoke+"; "+phone_probe],cwd=root,check=True)
            temporary = marker.with_suffix(".tmp")
            temporary.write_text(json.dumps({"fingerprint":signature}),encoding="utf-8")
            temporary.replace(marker)
        return env_python


def main():
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,"reconfigure"):
            stream.reconfigure(encoding="utf-8",errors="backslashreplace")
    parser = argparse.ArgumentParser(description="MediaHub first-run launcher")
    parser.add_argument("--setup-only",action="store_true")
    parser.add_argument("--repair",action="store_true")
    parser.add_argument("--tray",action="store_true",help="Run with a desktop tray controller")
    args, forward = parser.parse_known_args()
    try:
        python = setup(ROOT, args.repair)
        if args.setup_only:
            print("MediaHub dependency environment is ready.",flush=True)
            return 0
        if args.tray:
            command = [str(python),"-m","mediahub.tray",*forward]
            if sys.platform == "darwin":
                # Do not keep a second Python launcher alive for the menu-bar app.
                os.chdir(ROOT)
                os.execv(str(python), command)
            return subprocess.call(command,cwd=ROOT)
        return subprocess.call([str(python),str(ROOT/"bootstrap.py"),*forward],cwd=ROOT)
    except (OSError,RuntimeError,subprocess.CalledProcessError) as exc:
        print(f"MediaHub setup failed: {type(exc).__name__}: {exc}",file=sys.stderr,flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
