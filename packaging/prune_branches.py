"""Remove merged, unchanged development branches only; protect active work."""
from __future__ import annotations
import os
from prune_releases import REPO,api,git
from auto_merge import pages,PREFIXES

def plan(branches,closed,opened):
    active={part.get("ref") for pr in opened for part in (pr.get("head") or {},pr.get("base") or {})
            if (part.get("repo") or {}).get("full_name")==REPO}
    merged={(p["head"]["ref"],p["head"]["sha"]) for p in closed
            if p.get("merged_at") and (p.get("head",{}).get("repo") or {}).get("full_name")==REPO
            and (p.get("base",{}).get("repo") or {}).get("full_name")==REPO
            and p["base"].get("ref")=="main"}
    return [(b["name"],b["commit"]["sha"]) for b in branches
            if b["name"].startswith(PREFIXES) and b.get("protected") is False and b["name"] not in active
            and (b["name"],b["commit"]["sha"]) in merged]

def main():
    if os.environ.get("GITHUB_REPOSITORY")!=REPO:
        raise RuntimeError("restricted repository")
    root=f"repos/{REPO}"
    candidates=plan(pages(root+"/branches"),pages(root+"/pulls?state=closed&base=main"),pages(root+"/pulls?state=open"))
    for name,sha in candidates:
        # Re-read live branch metadata, including protection, rather than
        # assuming the initial unprotected snapshot is still valid.
        current=next((b for b in pages(root+"/branches") if b.get("name")==name),None)
        if (not current or current.get("protected") is not False
                or current.get("commit",{}).get("sha")!=sha):
            print("Skipped changed or protected branch:",name,flush=True)
            continue
        if not plan([current],pages(root+"/pulls?state=closed&base=main"),pages(root+"/pulls?state=open")):
            continue
        ref="refs/heads/"+name
        git("push","--force-with-lease="+ref+":"+sha,"origin",":"+ref)
        print("Deleted merged branch:",name,flush=True)

if __name__=="__main__":
    main()
