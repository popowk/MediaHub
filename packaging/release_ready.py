"""Resolve only a green, unpublished exact main revision for source release."""
from __future__ import annotations
import os
import sys
from auto_merge import ci_runs, main_ci_state, pages
from prune_releases import REPO, channel, complete

def needs_release(releases, sha, tag=""):
    if tag:
        return not any(r.get("tag_name")==tag and r.get("target_commitish")==sha
                       and channel(r)=="stable" and complete(r) for r in releases)
    return not any(r.get("target_commitish")==sha and channel(r)=="dev"
                   and complete(r) for r in releases)

def main():
    if os.environ.get("GITHUB_REPOSITORY")!=REPO:
        raise RuntimeError("restricted repository")
    sha,tag=sys.argv[1:3]
    if main_ci_state(ci_runs(sha))!="success":
        return 1
    releases=pages(f"repos/{REPO}/releases")
    return 0 if needs_release(releases,sha,tag) else 1

if __name__=="__main__":
    sys.exit(main())
