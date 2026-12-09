"""Retain the newest complete MediaHub release per update channel.
Do not delete Git tags, drafts, unrecognized releases or newer incomplete builds.
Run with GH_TOKEN and GITHUB_REPOSITORY in trusted repository CI.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

REQUIRED = {"mediahub-source.zip", "SHA256SUMS.txt",
            "MediaHub-macOS.dmg", "MediaHub-Windows-Setup.exe"}
TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-dev\.[0-9a-f]{12})?")
REPO = "popowk/MediaHub"


def channel(item):
    if item.get("draft") or not item.get("published_at"):
        return None
    match = TAG.fullmatch(item.get("tag_name", ""))
    if not match:
        return None
    is_dev = "-dev." in item["tag_name"]
    if bool(item.get("prerelease")) != is_dev:
        return None
    return "dev" if is_dev else "stable"


def rank(item):
    version = tuple(map(int, TAG.fullmatch(item["tag_name"]).groups()))
    date = item["published_at"]
    return (date, item["id"]) if channel(item) == "dev" else (version, date, item["id"])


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


def main():
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise RuntimeError("release cleanup is restricted to MediaHub")
    path = f"repos/{REPO}/releases"
    # Slurp retains page boundaries; flatten every page.
    pages = api(path+"?per_page=100", "--paginate", "--slurp")
    releases = [item for page in pages for item in page]
    keep, remove = cleanup_plan(releases)
    print("Keeping complete releases:", [r["tag_name"] for r in keep], flush=True)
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


if __name__ == "__main__":
    main()
