"""Retain the newest complete MediaHub release per update channel.
Delete old release tags and orphaned generated dev tags; preserve drafts, unknown tags and newer builds.
Run with GH_TOKEN and GITHUB_REPOSITORY in trusted repository CI.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

REQUIRED = {"mediahub-source.zip", "SHA256SUMS.txt",
            "MediaHub-macOS.dmg", "MediaHub-Windows-Setup.exe"}
TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-dev(?:\.[0-9a-f]{12})?)?")
REPO = "popowk/MediaHub"


def channel(item):
    if item.get("draft") or not item.get("published_at"):
        return None
    match = TAG.fullmatch(item.get("tag_name", ""))
    if not match:
        return None
    is_dev = "-dev" in item["tag_name"]
    if bool(item.get("prerelease")) != is_dev:
        return None
    return "dev" if is_dev else "stable"


def rank(item):
    version = tuple(map(int, TAG.fullmatch(item["tag_name"]).groups()))
    date = item["published_at"]
    return (version, date, item["id"])


def complete(item):
    assets = {a["name"]: a for a in item.get("assets", []) if a.get("state") == "uploaded"}
    return REQUIRED.issubset(assets) and all(
        type(assets[name].get("size")) is int and assets[name]["size"] > 0
        and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", assets[name].get("digest") or "")
        for name in REQUIRED)


def cleanup_plan(releases):
    keep, remove = [], []
    for kind in ("stable", "dev"):
        candidates = [r for r in releases if channel(r) == kind]
        finished = [r for r in candidates if complete(r)]
        if not finished:
            continue
        newest = max(finished, key=rank)
        keep.append(newest)
        remove.extend(r for r in candidates if rank(r) < rank(newest))
    return keep, remove


def api(path, *args):
    result = subprocess.run(["gh", "api", path, *args], check=True, stdout=subprocess.PIPE,
                            encoding="utf-8")
    return json.loads(result.stdout) if result.stdout.strip() else None


def git(*args):
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE,
                          encoding="utf-8").stdout.strip()


def is_generated_dev(tag, commit):
    if not isinstance(tag,str) or not isinstance(commit,str):
        return False
    if re.fullmatch(r"v0\.1\.0-dev\.[0-9a-f]{12}",tag):
        return commit.startswith(tag.rsplit(".",1)[1])
    return bool(re.fullmatch(r"v0\.1\.[1-9][0-9]*-dev",tag))


def tag_snapshot():
    # Fetch current refs; do not rely on the runner's stale checkout.
    git("fetch","--tags","--force","origin")
    return {line.split("\t",1)[1].removeprefix("refs/tags/"):line.split("\t",1)[0]
            for line in git("ls-remote","--tags","--refs","origin").splitlines() if line}


def tag_commit(name):
    return git("rev-parse","refs/tags/"+name+"^{commit}")


def ancestor(old,new):
    result=subprocess.run(["git","merge-base","--is-ancestor",old,new],check=False)
    if result.returncode not in (0,1):
        raise RuntimeError("unable to verify tag ancestry")
    return result.returncode==0


def delete_tag(name,sha):
    ref="refs/tags/"+name
    # Lease prevents removal if someone changes a tag after inspection.
    git("push","--force-with-lease="+ref+":"+sha,"origin",":"+ref)
    print("Deleted old tag:",name,flush=True)


def prune_tags(path,keep,deleted):
    tags=tag_snapshot()
    # Preserve every release (including drafts and unrecognized names).
    remaining=[r for page in api(path+"?per_page=100","--paginate","--slurp") for r in page]
    protected={r["tag_name"] for r in remaining}
    for retained in keep:
        fresh=api(path+"/"+str(retained["id"]))
        name=retained["tag_name"]
        if not complete(fresh) or fresh.get("tag_name")!=name or name not in tags:
            raise RuntimeError("retained release or tag changed; abort tag cleanup")
        newest=tag_commit(name)
        for old,sha in tags.items():
            if old in protected or old==name:
                continue
            match=TAG.fullmatch(old)
            if not match:
                continue
            old_commit=tag_commit(old)
            old_version=tuple(map(int,match.groups()))
            new_version=tuple(map(int,TAG.fullmatch(name).groups()))
            if old_version>new_version or not ancestor(old_commit,newest):
                continue
            # Stable tags are removed only when their old release was deleted in
            # this run; orphan dev tags must match the reserved generated format.
            known=deleted.get(old)==channel(retained)
            orphan_dev=channel(retained)=="dev" and is_generated_dev(old,old_commit)
            if known or orphan_dev:
                delete_tag(old,sha)

def main():
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise RuntimeError("release cleanup is restricted to MediaHub")
    path = f"repos/{REPO}/releases"
    # Slurp retains page boundaries; flatten every page.
    pages = api(path+"?per_page=100", "--paginate", "--slurp")
    releases = [item for page in pages for item in page]
    keep, remove = cleanup_plan(releases)
    print("Keeping complete releases:", [r["tag_name"] for r in keep], flush=True)
    deleted={}
    for old in remove:
        # Recheck the retained release and the specific old release before mutation.
        retained = next(r for r in keep if channel(r) == channel(old))
        current = api(path+"/"+str(retained["id"]))
        candidate = api(path+"/"+str(old["id"]))
        if (not complete(current) or channel(current) != channel(candidate)
                or channel(candidate) is None or rank(candidate) >= rank(current)
                or candidate["tag_name"] != old["tag_name"]):
            raise RuntimeError("release changed during cleanup; aborting")
        api(path+"/"+str(old["id"]), "-X", "DELETE")
        print("Deleted old release and assets:", old["tag_name"], flush=True)
        deleted[old["tag_name"]]=channel(old)
    if keep:
        prune_tags(path,keep,deleted)


if __name__ == "__main__":
    main()
