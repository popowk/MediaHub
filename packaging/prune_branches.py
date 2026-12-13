"""Remove merged or explicitly verified superseded branches; protect active work."""
from __future__ import annotations
import os
from prune_releases import REPO,api,git
from auto_merge import pages,PREFIXES

# These exact branch heads were verified file-by-file at the integration
# commits for #38, #40, #42 and #74. #19, #26 and #32 remain excluded because
# their branch tips or implementations differ from the integrated versions.
# The newest covering commit must remain in main's history.
INTEGRATION_SHA="7d1fe15d09a217a238fdbc6a9d93994cc3d8381c"
SUPERSEDED={
    28:("fix/recover-interrupted-pr-ci","fab9e4c3a5613a2851681e2980348d88df8d8ce6"),
    29:("fix/gateway-stream-error-attribution","94dea409a140ac17cb97a7cd2de53aa7a2ed1318"),
    31:("fix/account-scheduler-idle-query-efficiency","f424bfd38a4f6e57ddd8f6130f43bc58dbcbcb5f"),
    33:("fix/skip-unchanged-managed-update-files","24396367f7d4601b9da292860674d51deee16ac8"),
    35:("fix/realtime-stream-resource-release","9854b83f408c882dca96c709849e81da620b76a1"),
    36:("fix/cleanup-recheck-protected-branches","97c27a7aa831d05f114f487e4e3ed501eb1f80fd"),
    37:("fix/resume-interrupted-update-download","168f3be0bbd6cbb31cf9433c41fc25a323a21082"),
    39:("fix/xhs-status-request-scope","567076dea068ce9828178676952d9a512d09027d"),
    41:("chore/final-unused-import-cleanup","b8dd60f84317f980662936552c81b60c1e80e828"),
    68:("fix/xhs-logout-wake-guard","932303185e3b7923cddb3a2d10dcf0a50dd5d92f"),
    69:("fix/douyin-local-transport-recovery","c24fe248c841c47c7b776bed53571ce527f3eb14"),
    70:("fix/dm-independent-endpoint-refill","d7671f41920871642b72261c21c4cb59e0917cdc"),
    71:("fix/dm-delivery-stage-timing","04a26d53f8ceac94d32a756e1ee865433ec6f0e8"),
    72:("fix/channels-batch-message-dedup","37c6dd659d5360e0c86b507008b09a1c5beb2319"),
}

def integrated(root):
    # Verify the specific covering commit is still in the current main history.
    main=api(root+"/git/ref/heads/main")["object"]["sha"]
    comparison=api(root+"/compare/"+INTEGRATION_SHA+"..."+main)
    return (comparison.get("behind_by")==0
            and comparison.get("status") in ("ahead","identical"))

def verified_superseded(closed):
    return {SUPERSEDED[p["number"]] for p in closed
            if p.get("number") in SUPERSEDED and p.get("state")=="closed"
            and not p.get("merged_at")
            and (p.get("user") or {}).get("login")=="popowk"
            and (p.get("head",{}).get("repo") or {}).get("full_name")==REPO
            and (p.get("base",{}).get("repo") or {}).get("full_name")==REPO
            and p["base"].get("ref")=="main"
            and (p["head"].get("ref"),p["head"].get("sha"))==SUPERSEDED[p["number"]]}

def plan(branches,closed,opened,allow_superseded=False):
    active={part.get("ref") for pr in opened for part in (pr.get("head") or {},pr.get("base") or {})
            if (part.get("repo") or {}).get("full_name")==REPO}
    merged={(p["head"]["ref"],p["head"]["sha"]) for p in closed
            if p.get("merged_at") and (p.get("head",{}).get("repo") or {}).get("full_name")==REPO
            and (p.get("base",{}).get("repo") or {}).get("full_name")==REPO
            and p["base"].get("ref")=="main"}
    if allow_superseded:
        merged.update(verified_superseded(closed))
    return [(b["name"],b["commit"]["sha"]) for b in branches
            if b["name"].startswith(PREFIXES) and b.get("protected") is False and b["name"] not in active
            and (b["name"],b["commit"]["sha"]) in merged]

def main():
    if os.environ.get("GITHUB_REPOSITORY")!=REPO:
        raise RuntimeError("restricted repository")
    root=f"repos/{REPO}"
    branches=pages(root+"/branches")
    closed=pages(root+"/pulls?state=closed&base=main")
    opened=pages(root+"/pulls?state=open")
    # No additional API requests on ordinary merged-only cleanup runs.
    superseded=verified_superseded(closed)
    has_superseded=any((b["name"],b["commit"]["sha"]) in superseded for b in branches)
    allow_superseded=has_superseded and integrated(root)
    candidates=plan(branches,closed,opened,allow_superseded)
    for name,sha in candidates:
        # Re-read live branch metadata, including protection, rather than
        # assuming the initial unprotected snapshot is still valid.
        current=next((b for b in pages(root+"/branches") if b.get("name")==name),None)
        if (not current or current.get("protected") is not False
                or current.get("commit",{}).get("sha")!=sha):
            print("Skipped changed or protected branch:",name,flush=True)
            continue
        verified=(name,sha) in SUPERSEDED.values()
        if not plan([current],pages(root+"/pulls?state=closed&base=main"),pages(root+"/pulls?state=open"),
                    allow_superseded and verified and integrated(root)):
            continue
        ref="refs/heads/"+name
        git("push","--force-with-lease="+ref+":"+sha,"origin",":"+ref)
        print("Deleted verified integrated branch:",name,flush=True)

if __name__=="__main__":
    main()
