"""Merge only trusted, same-repository, tested development PRs.
Run exclusively from the default branch, never execute the candidate's code.
"""
from __future__ import annotations
import os
import subprocess
import time
from prune_releases import REPO, api

PREFIXES=("feat/","fix/","chore/","refactor/","compat/","perf/")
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

def latest_pr_run(runs,pr):
    head=pr["head"]["sha"]
    relevant=[r for r in runs if r.get("event")=="pull_request" and r.get("head_sha")==head]
    return max(relevant,key=lambda r:(r.get("run_number",0),r.get("run_attempt",0)),default=None)

def run_matches_base(run,pr,main_sha,up_to_date=False):
    return up_to_date or any(p.get("number")==pr["number"] and
        (p.get("base") or {}).get("sha")==main_sha and
        (p.get("head") or {}).get("sha")==pr["head"]["sha"] for p in run.get("pull_requests",[]))

def tested(runs,pr,main_sha,up_to_date=False):
    # The exact latest PR head must have passed a pull_request Core CI run.
    # If main advanced, require proof the test merge used the current main.
    run=latest_pr_run(runs,pr)
    return bool(run and run.get("status")=="completed" and
                run.get("conclusion")=="success" and
                run_matches_base(run,pr,main_sha,up_to_date))

INTERRUPTED={"cancelled","stale","timed_out"}

def interrupted_jobs(jobs):
    # A matrix run may report failure when a required runner was cancelled.
    # Require positive evidence from every job; never retry a failed test.
    # Skipped optional release dispatch is normal on pull requests.
    if not jobs:
        return False
    interrupted=False
    for job in jobs:
        if job.get("status")!="completed":
            return False
        conclusion=job.get("conclusion")
        if conclusion in INTERRUPTED:
            # A timed-out/cancelled job may already contain a failed step.
            if any(step.get("conclusion")=="failure" for step in job.get("steps",[])):
                return False
            interrupted=True
        elif conclusion=="success":
            continue
        elif conclusion=="skipped" and job.get("name")=="publish-dispatch":
            continue
        else:
            return False
    return interrupted

def run_jobs(run_id,attempt):
    return [row for page in api(f"repos/{REPO}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
                                "--paginate","--slurp") for row in page.get("jobs",[])]

def recoverable_pr_run(runs,pr,main_sha,up_to_date=False):
    # Retry interrupted infrastructure runs once, never genuine failures,
    # obsolete revisions, already running jobs or an exhausted retry.
    run=latest_pr_run(runs,pr)
    if not run or run.get("status")!="completed":
        return None
    run_id=run.get("id")
    if type(run_id) is not int or run_id<=0 or run.get("run_attempt")!=1:
        return None
    if not run_matches_base(run,pr,main_sha,up_to_date):
        return None
    conclusion=run.get("conclusion")
    if conclusion not in INTERRUPTED and conclusion!="failure":
        return None
    # Inspect jobs even for aggregate cancellations: do not mask an already
    # failed sibling or a failed step inside an interrupted job.
    if not interrupted_jobs(run_jobs(run_id,1)):
        return None
    return run_id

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

def recoverable_main_run(runs, main_sha):
    """Recover only an interrupted first attempt for the exact current main."""
    relevant=[r for r in runs if r.get("head_branch")=="main"
              and r.get("head_sha")==main_sha
              and r.get("event") in ("push","workflow_dispatch")]
    run=max(relevant,key=lambda r:(r.get("run_number",0),r.get("run_attempt",0)),default=None)
    if not run or run.get("status")!="completed" or run.get("run_attempt")!=1:
        return None
    run_id=run.get("id")
    if type(run_id) is not int or run_id<=0:
        return None
    if run.get("conclusion") not in INTERRUPTED|{"failure"}:
        return None
    if not interrupted_jobs(run_jobs(run_id,1)):
        return None
    return run_id


def dispatch_if_missing(sha, *, parent=None):
    """A newly pushed ref can become visible before its Actions run."""
    ref=f"repos/{REPO}/git/ref/heads/main"
    recovery=parent is None and os.environ.get("GITHUB_EVENT_NAME")!="workflow_run"
    # A scheduled/manual repair can wait for the Actions index to settle.
    for delay in ((0,10,50) if recovery else (0,3,7)):
        if delay:
            time.sleep(delay)
        if api(ref)["object"]["sha"]!=sha or main_ci_state(ci_runs(sha))!="missing":
            return False
    # Only our own squash merge is known to suppress the push event.
    # Other workflow completions must never race a delayed push. The
    # scheduled/manual recovery will pick up a genuinely missing run.
    if parent is None and not recovery:
        return False
    if api(ref)["object"]["sha"]!=sha:
        return False
    cmd=["gh","workflow","run","ci.yml","--repo",REPO,"--ref","main"]
    if parent is not None:
        cmd.extend(["-f","merge_parent="+parent])
    subprocess.run(cmd,check=True)
    return True

def merge_current(root,number,head):
    """A concurrent merger owns its own CI. Never submit a second PUT."""
    path=f"{root}/pulls/{number}"
    try:
        result=api(path+"/merge","-X","PUT","-f","sha="+head,"-f","merge_method=squash")
    except subprocess.CalledProcessError:
        # The CLI does not expose a reliable HTTP status here. Re-read only,
        # and preserve the original failure unless the very same head merged.
        for delay in (0,1,2):
            if delay:
                time.sleep(delay)
            current=api(path)
            if (current.get("head",{}).get("sha")!=head or
                    current.get("base",{}).get("ref")!="main"):
                break
            if current.get("merged") is True and current.get("merge_commit_sha"):
                return None
        raise
    if not result.get("merged"):
        raise RuntimeError("GitHub declined merge")
    return result

def main():
    if os.environ.get("GITHUB_REPOSITORY")!=REPO:
        raise RuntimeError("restricted repository")
    root=f"repos/{REPO}"
    main_sha=api(root+"/git/ref/heads/main")["object"]["sha"]
    main_runs=ci_runs(main_sha)
    state=main_ci_state(main_runs)
    if state=="missing":
        if dispatch_if_missing(main_sha):
            print("Dispatched missing main CI; merge deferred")
        else:
            print("Waiting for current main CI; no duplicate dispatch")
        return
    if state in INTERRUPTED|{"failure"}:
        # GitHub can mark an entire matrix run as failure when a runner was
        # merely cancelled. Recover once, never retry an actual failed test.
        retry_id=recoverable_main_run(main_runs,main_sha)
        if retry_id is not None and api(root+"/git/ref/heads/main")["object"]["sha"]==main_sha:
            if recoverable_main_run(ci_runs(main_sha),main_sha)==retry_id:
                subprocess.run(["gh","run","rerun",str(retry_id),"--failed","--repo",REPO],check=True)
                print("Retried interrupted main CI; merge deferred:",retry_id)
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
        runs=ci_runs(head)
        up_to_date=comparison.get("behind_by")==0
        if not tested(runs,pr,main_sha,up_to_date):
            retry_id=recoverable_pr_run(runs,pr,main_sha,up_to_date)
            if retry_id is not None:
                if api(root+"/git/ref/heads/main")["object"]["sha"]!=main_sha:
                    return
                fresh=api(root+"/pulls/"+str(pr["number"]))
                if not eligible(fresh) or fresh["head"]["sha"]!=head or fresh.get("mergeable") is not True:
                    continue
                # Recheck the latest attempt immediately before requesting a retry.
                if recoverable_pr_run(ci_runs(head),fresh,main_sha,up_to_date)==retry_id:
                    subprocess.run(["gh","run","rerun",str(retry_id),"--failed","--repo",REPO],check=True)
                    print("Retried interrupted PR CI; merge deferred:",pr["number"])
                    return
            print("PR needs current passing CI:",pr["number"])
            continue
        if api(root+"/git/ref/heads/main")["object"]["sha"]!=main_sha:
            return
        # REST merge checks exact head SHA; GitHub enforces repository rules.
        fresh=api(root+"/pulls/"+str(pr["number"]))
        if not eligible(fresh) or fresh["head"]["sha"]!=head or fresh.get("mergeable") is not True:
            continue
        result=merge_current(root,pr["number"],head)
        if result is None:
            print("Concurrent merge confirmed; no duplicate merge or CI dispatch:",pr["number"])
            return
        print("Merged PR",pr["number"],result.get("sha"))
        # GITHUB_TOKEN merges do not emit a new push-triggered CI run.
        dispatch_if_missing(result["sha"],parent=main_sha)
        return
    print("No eligible tested PR")

if __name__=="__main__":
    main()
