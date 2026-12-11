"""Build the installable source payload, without developer-only files."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from mediahub.install_update import TOP_FILES, allowed_file
from mediahub.updates import inspect_archive

RUNTIME_ROOTS=tuple(sorted(TOP_FILES-{"release-info.json"}))+("mediahub",)


def build(output, tag, sha, root=ROOT):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?",tag):
        raise ValueError("invalid release tag")
    if not re.fullmatch(r"[0-9a-f]{40}",sha):
        raise ValueError("invalid release SHA")
    root=Path(root).resolve()
    output=Path(output).resolve()
    output.parent.mkdir(parents=True,exist_ok=True)
    # Archive the exact reviewed commit, not local working-tree files.
    # Keep all production modules, static assets and installation entrypoints.
    with tempfile.TemporaryDirectory(dir=output.parent,prefix=".mediahub-build-") as tmp:
        archive=Path(tmp)/"payload.zip"
        subprocess.run(["git","archive","--format=zip",f"--output={archive}",sha,"--",*RUNTIME_ROOTS],
                       cwd=root,check=True)
        with zipfile.ZipFile(archive,"a",compression=zipfile.ZIP_DEFLATED) as z:
            names=[i.filename for i in z.infolist() if not i.is_dir()]
            if any(not allowed_file(n) or (n not in TOP_FILES and not n.startswith("mediahub/")) for n in names):
                raise ValueError("unexpected file in runtime payload")
            if "release-info.json" in names or not set(RUNTIME_ROOTS[:-1]).issubset(names):
                raise ValueError("invalid runtime payload root files")
            managed={name:hashlib.sha256(z.read(name)).hexdigest() for name in names}
            z.writestr("release-info.json",json.dumps({"tag":tag,"sha":sha,"managed_files":managed}))
        inspect_archive(archive)
        archive.replace(output)
    return output


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--tag",required=True)
    parser.add_argument("--sha",required=True)
    args=parser.parse_args()
    build(args.output,args.tag,args.sha)
