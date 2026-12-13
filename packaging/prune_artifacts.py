"""Prune superseded generated Actions artifacts, not release attachments or logs."""
from __future__ import annotations

import os
from collections import defaultdict
from prune_releases import REPO, api, channel, complete

# GitHub's repository token has a finite hourly API allowance. Bound each
# pass; daily cleanup and subsequent complete publications drain older items.
MAX_DELETE=150
WORKFLOWS={
    ".github/workflows/ci.yml":{"workbench-preview"},
    ".github/workflows/release.yml":{"source-package","desktop-macOS","desktop-Windows"},
}


def paged(path,key):
    separator="&" if "?" in path else "?"
    return [row for page in api(path+separator+"per_page=100","--paginate","--slurp")
            for row in (page[key] if key else page)]


def protected_shas(releases,branches,pulls):
    protected={r.get("target_commitish") for r in releases}
    protected.update(b["commit"]["sha"] for b in branches)
    protected.update((p.get("head") or {}).get("sha") for p in pulls)
    return protected


def matches(artifact,run,repo_id,protected):
    ref=artifact.get("workflow_run") or {}
    return (artifact.get("expired") is False
            and type(artifact.get("id")) is int
            and ref.get("id")==run.get("id")
            and ref.get("repository_id")==repo_id
            and ref.get("head_repository_id")==repo_id
            and (run.get("head_repository") or {}).get("id")==repo_id
            and run.get("status")=="completed"
            and artifact.get("name") in WORKFLOWS.get(run.get("path"),set())
            and ref.get("head_sha")==run.get("head_sha")
            and bool(ref.get("head_sha")) and ref["head_sha"] not in protected)


def candidates(artifacts,runs,repo_id,protected):
    by_id={r["id"]:r for r in runs}
    # Retain the latest two completed runs of each known workflow for
    # comparison/diagnostics even when their branches have been removed.
    recent=set()
    for path in WORKFLOWS:
        ordered=sorted((r for r in runs if r.get("path")==path and r.get("status")=="completed"),
                       key=lambda r:(r.get("run_number",0),r.get("run_attempt",0)),reverse=True)
        recent.update(r["id"] for r in ordered[:2])
    return sorted((a for a in artifacts
                   if (a.get("workflow_run") or {}).get("id") in by_id
                   and (a.get("workflow_run") or {}).get("id") not in recent
                   and matches(a,by_id[a["workflow_run"]["id"]],repo_id,protected)),
                  key=lambda a:(a.get("created_at") or "",a["id"]))


def main():
    if os.environ.get("GITHUB_REPOSITORY")!=REPO:
        raise RuntimeError("restricted repository")
    root="repos/"+REPO
    repo_id=api(root)["id"]
    releases=paged(root+"/releases",None)
    if not any(channel(r) and complete(r) for r in releases):
        print("No complete published release; preserve build artifacts")
        return
    protected=protected_shas(releases,paged(root+"/branches",None),
                             paged(root+"/pulls?state=open",None))
    runs=[]
    for path in WORKFLOWS:
        name=path.rsplit("/",1)[-1]
        runs.extend(paged(root+"/actions/workflows/"+name+"/runs?status=completed","workflow_runs"))
    items=candidates(paged(root+"/actions/artifacts","artifacts"),runs,repo_id,protected)
    grouped=defaultdict(list)
    for artifact in items[:MAX_DELETE]:
        grouped[artifact["workflow_run"]["id"]].append(artifact)
    removed=freed=0
    for run_id,group in grouped.items():
        run=api(root+"/actions/runs/"+str(run_id))
        # A rerun or new PR may have started since the initial listing.
        # Revalidate the run and its artifacts before removing its old IDs.
        if run.get("status")!="completed":
            continue
        current=protected_shas(paged(root+"/releases",None),
                               paged(root+"/branches",None),
                               paged(root+"/pulls?state=open",None))
        for artifact in group:
            if matches(artifact,run,repo_id,current):
                api(root+"/actions/artifacts/"+str(artifact["id"]),"-X","DELETE")
                removed+=1
                freed+=artifact.get("size_in_bytes") or 0
    print(f"Removed {removed} obsolete build artifacts ({freed} bytes); candidates={len(items)}",flush=True)


if __name__=="__main__":
    main()
