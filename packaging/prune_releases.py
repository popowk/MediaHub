"""Retain the newest complete MediaHub release per update channel.
Delete old release tags and orphaned generated dev tags; preserve unknown drafts, unknown tags and newer builds.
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

# Explicitly reviewed abandoned draft, never a blanket draft-deletion policy.
OBSOLETE_DRAFTS = {476581961: ("v0.1.508-dev", "57545ac78d289208755adec9921692f2bb481af3",
                               "2026-12-10T11:41:00Z")}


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


def retained_commit(item, tags):
    """Trust only a complete release whose tag resolves to its published SHA."""
    name=item.get("tag_name")
    target=item.get("target_commitish")
    if (not channel(item) or not complete(item) or name not in tags
            or not isinstance(target,str) or not re.fullmatch(r"[0-9a-f]{40}",target)):
        raise RuntimeError("cannot verify retained release and tag; preserve history")
    ref="refs/tags/"+name
    if git("rev-parse",ref)!=tags[name] or tag_commit(name)!=target:
        raise RuntimeError("retained release tag does not match published commit; preserve history")
    return target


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
        if fresh.get("tag_name")!=name or channel(fresh)!=channel(retained):
            raise RuntimeError("retained release or tag changed; abort tag cleanup")
        newest=retained_commit(fresh,tags)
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


def obsolete_draft(item):
    expected=OBSOLETE_DRAFTS.get(item.get("id"))
    return (expected is not None and item.get("draft") is True
            and not item.get("published_at")
            and (item.get("tag_name"),item.get("target_commitish"),item.get("updated_at"))==expected)


def prune_obsolete_draft(path, old, retained, tags, verified_sha):
    # The publishing and cleanup workflows share a concurrency group.
    # Re-read the exact draft and newer complete release before deleting.
    candidate=api(path+"/"+str(old["id"]))
    current=api(path+"/"+str(retained["id"]))
    if (not obsolete_draft(candidate) or channel(current)!="dev"
            or current.get("tag_name")!=retained["tag_name"]
            or current.get("target_commitish")!=verified_sha
            or not complete(current)):
        return False
    old_name=candidate["tag_name"]
    new_name=current["tag_name"]
    if tuple(map(int,TAG.fullmatch(old_name).groups()))>=tuple(map(int,TAG.fullmatch(new_name).groups())):
        return False
    ref="refs/tags/"+new_name
    if git("ls-remote","--refs","origin",ref)!=tags[new_name]+"\t"+ref:
        return False
    old_sha=candidate["target_commitish"]
    old_ref="refs/tags/"+old_name
    remote=git("ls-remote","--refs","origin",old_ref)
    if old_name in tags:
        if (remote!=tags[old_name]+"\t"+old_ref or git("rev-parse",old_ref)!=tags[old_name]
                or tag_commit(old_name)!=old_sha):
            return False
    elif remote:
        return False
    if not ancestor(old_sha,verified_sha):
        return False
    api(path+"/"+str(candidate["id"]),"-X","DELETE")
    print("Deleted verified obsolete draft and assets:",old_name,flush=True)
    return True


def main():
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise RuntimeError("release cleanup is restricted to MediaHub")
    path = f"repos/{REPO}/releases"
    # Slurp retains page boundaries; flatten every page.
    pages = api(path+"?per_page=100", "--paginate", "--slurp")
    releases = [item for page in pages for item in page]
    keep, remove = cleanup_plan(releases)
    print("Keeping complete releases:", [r["tag_name"] for r in keep], flush=True)
    # Validate every retained tag before the first destructive action.
    # A missing or mismatched published tag must not cost a recovery package.
    tags=tag_snapshot() if keep else {}
    verified={}
    for retained in keep:
        fresh=api(path+"/"+str(retained["id"]))
        if fresh.get("tag_name")!=retained["tag_name"] or channel(fresh)!=channel(retained):
            raise RuntimeError("retained release changed; preserve history")
        verified[retained["id"]]=retained_commit(fresh,tags)
    deleted={}
    for old in remove:
        # Recheck the retained release and the specific old release before mutation.
        retained = next(r for r in keep if channel(r) == channel(old))
        current = api(path+"/"+str(retained["id"]))
        candidate = api(path+"/"+str(old["id"]))
        if (not complete(current) or current.get("tag_name")!=retained["tag_name"]
                or channel(current)!=channel(retained) or channel(current) != channel(candidate)
                or channel(candidate) is None or rank(candidate) >= rank(current)
                or candidate["tag_name"] != old["tag_name"]
                or current.get("target_commitish")!=verified[retained["id"]]):
            raise RuntimeError("release changed during cleanup; aborting")
        # Re-read the retained remote ref before deleting the old release.
        ref="refs/tags/"+current["tag_name"]
        if git("ls-remote","--refs","origin",ref)!=tags[current["tag_name"]]+"\t"+ref:
            raise RuntimeError("retained tag changed during cleanup; aborting")
        old_name=candidate["tag_name"]
        old_ref="refs/tags/"+old_name
        if (old_name not in tags or git("rev-parse",old_ref)!=tags[old_name]
                or git("ls-remote","--refs","origin",old_ref)!=tags[old_name]+"\t"+old_ref
                or not ancestor(tag_commit(old_name),verified[retained["id"]])):
            print("Preserving release with unverifiable or divergent tag:",old_name,flush=True)
            continue
        api(path+"/"+str(old["id"]), "-X", "DELETE")
        print("Deleted old release and assets:", old["tag_name"], flush=True)
        deleted[old["tag_name"]]=channel(old)
    latest_dev=next((r for r in keep if channel(r)=="dev"),None)
    if latest_dev:
        for old in releases:
            if obsolete_draft(old) and prune_obsolete_draft(path,old,latest_dev,tags,verified[latest_dev["id"]]):
                deleted[old["tag_name"]]="dev"
    if keep:
        prune_tags(path,keep,deleted)


if __name__ == "__main__":
    main()
