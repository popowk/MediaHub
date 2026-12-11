"""Merge only trusted, same-repository, tested development PRs.
Run exclusively from the default branch, never execute the candidate's code.
"""
from __future__ import annotations
import os
import subprocess
from prune_releases import REPO, api

PREFIXES=("feat/","fix/","chore/")
HOLD={"hold","do-not-merge","wip"}

def pages(path):
    separator="&" if "?" in path else "?"
    return [row for page in api(path+separator+"per_page=100","--paginate","--slurp") for row in page]

def eligible(pr):
    head=pr.get("head") or {}
    base=pr.get("base") or {}
    return (pr.get("state")=="open" and not pr.get("draft") and
            (pr.get("user") or {}).get("login")=="popowk" and
            (head.get("repo") or {}).get("full_name")==REPO and
            (base.get("repo") or {}).get("full_name")==REPO and base.get("ref")=="main" and
            isinstance(head.get("ref"),str) and head["ref"].startswith(PREFIXES) and
            not HOLD.intersection(str(l.get("name","")).lower() for l in pr.get("labels",[])))

def tested(runs,pr,main_sha,up_to_date=False):
    # The exact latest PR head must have passed a pull_request Core CI run.
    # If main advanced, require proof the test merge used the current main.
    head=pr["head"]["sha"]
    relevant=[r for r in runs if r.get("event")=="pull_request" and r.get("head_sha")==head]
    if not relevant:
        return False
    run=max(relevant,key=lambda r:(r.get("run_number",0),r.get("run_attempt",0)))
    if run.get("status")!="completed" or run.get("conclusion")!="success":
        return False
    return up_to_date or any(p.get("number")==pr["number"] and
        (p.get("base") or {}).get("sha")==main_sha and
        (p.get("head") or {}).get("sha")==head for p in run.get("pull_requests",[]))

def ci_runs(sha):
    return [row for page in api(f"repos/{REPO}/actions/workflows/ci.yml/runs?head_sha={sha}&per_page=100","--paginate","--slurp") for row in page.get("workflow_runs",[])]

def main_ci_state(runs):
    runs=[r for r in runs if r.get("head_branch")=="main" and r.get("event") in ("push","workflow_dispatch")]
    if not runs:
        return "missing"
    ordered=sorted(runs,key=lambda r:(r.get("run_number",0),r.get("run_attempt",0)),reverse=True)
    transient={"cancelled","timed_out","stale"}
    # A cancelled duplicate cannot invalidate a successful test of this
    # exact SHA. Still block newer active runs or genuine test failures.
    for run in ordered:
        if run.get("status")!="completed":
            return "running"
        conclusion=run.get("conclusion")
        if conclusion not in transient:
            return conclusion or "failure"
    return ordered[0].get("conclusion")

def dispatch():
    subprocess.run(["gh","workflow","run","ci.yml","--repo",REPO,"--ref","main"],check=True)

def main():
    if os.environ.get("GITHUB_REPOSITORY")!=REPO:
        raise RuntimeError("restricted repository")
    root=f"repos/{REPO}"
    main_sha=api(root+"/git/ref/heads/main")["object"]["sha"]
    state=main_ci_state(ci_runs(main_sha))
    if state in ("missing","cancelled","timed_out","stale"):
        dispatch()
        print("Dispatched recovery main CI; merge deferred:",state)
        return
    if state!="success":
        print("Main CI not green; automatic merge paused:",state)
        return
    for entry in pages(root+"/pulls?state=open&base=main"):
        if not eligible(entry):
            continue
        pr=api(root+"/pulls/"+str(entry["number"]))
        if not eligible(pr) or pr.get("mergeable") is not True:
            continue
        head=pr["head"]["sha"]
        comparison=api(root+"/compare/"+main_sha+"..."+head)
        if not tested(ci_runs(head),pr,main_sha,comparison.get("behind_by")==0):
            print("PR needs current passing CI:",pr["number"])
            continue
        if api(root+"/git/ref/heads/main")["object"]["sha"]!=main_sha:
            return
        # REST merge checks exact head SHA; GitHub enforces repository rules.
        fresh=api(root+"/pulls/"+str(pr["number"]))
        if not eligible(fresh) or fresh["head"]["sha"]!=head or fresh.get("mergeable") is not True:
            continue
        result=api(root+"/pulls/"+str(pr["number"])+"/merge","-X","PUT",
                   "-f","sha="+head,"-f","merge_method=squash")
        if not result.get("merged"):
            raise RuntimeError("GitHub declined merge")
        print("Merged PR",pr["number"],result.get("sha"))
        # GITHUB_TOKEN merges do not emit a new push-triggered CI run.
        dispatch()
        return
    print("No eligible tested PR")

if __name__=="__main__":
    main()
