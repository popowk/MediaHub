"""Remove merged or explicitly verified superseded branches; protect active work."""
from __future__ import annotations
import os
from prune_releases import REPO,api,git
from auto_merge import pages,PREFIXES

# Legacy feature branches are eligible for cleanup only, not automatic merge.
CLEANUP_PREFIXES=PREFIXES+("feature/","review/")

# Reviewed exact historical heads, including #26 (reapplied in #27),
# #32 (superseded by #38 and the indexed batch lookup in #75), and #19's
# later commit (WAL change detection and both regressions now on main).
# Require the reviewed main snapshot to remain an ancestor.
INTEGRATION_SHA="e41a2cb315a49147cff8f230010fa3598b959591"
ADVANCED_MERGED={
    19:("fix/realtime-inbox-notification-latency",
        "020c525703480ecfde8d93860cadfcd6a77ae158",
        "3943d72dde91b54d32adf1b7f528c016f6c065b8",
        "40f35b02db81d66b642081b0f2553418686f9387"),
}
SUPERSEDED={
    # Reviewed successors #117, #119, #123, #124, #130, #176 and #182.
    127:("compat/creatorhub-v0.13.0","6a503cd861e816eabb5ff801415c8bd360e3670e"),
    118:("feature/dm-task-diagnostics","0689146a21414be6dac851ec8f4b3c7b4b723c81"),
    112:("fix/comment-collection-coverage","fecb6c2abc321a0a0ed2830ab1a7980ee08d2f46"),
    114:("fix/comment-coverage-rebase","f7357194adb354eefba29cf9d1ad5733943b909c"),
    121:("fix/comment-notice-dedup-latency","710bce230c516c4cc3418cab3485de27c84a5c9e"),
    122:("fix/manual-dm-reply-receipts","ff5315a2d751f4e660399c8d6ea8abc6e82f8afb"),
    173:("fix/native-notification-count-and-source-state","e42bdb9e87b8d346e2575b405cd53dcba7f608c5"),
    180:("fix/report-work-details-page-size","1fdf5ce81ed1cd91ee0b9fa741ee602704c69904"),
    179:("fix/xhs-observed-traffic-overview","2d9b87ab5f0050814bd2c5d4b8943031ff2dadb0"),
    # #9 and #153 are covered by #159; #149 is covered by #151.
    9:("feat/inbox-historical-contacts","41b5a7724abdc780a57eb5f2fa149192e50118a3"),
    149:("feat/xhs-passive-notification-counts","8ad7de5ce0c31e3b73c31ccd6ccfbdcccdaa09d0"),
    153:("feat/local-contact-history-current","f92399b855c17a0eac016bf9dc7712eaeb2e4dce"),
    26:("chore/notification-log-render-efficiency","ad768f18cd4ce333f5f860673e678b05d8d0c1b7"),
    32:("fix/batch-metric-observation-lookups","1dfc56049668d9aa93baac8e30bd5cbe9fa7c3b9"),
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
    verified=set()
    for p in closed:
        if (p.get("state")!="closed" or (p.get("user") or {}).get("login")!="popowk"
                or (p.get("head",{}).get("repo") or {}).get("full_name")!=REPO
                or (p.get("base",{}).get("repo") or {}).get("full_name")!=REPO
                or p["base"].get("ref")!="main"):
            continue
        number=p.get("number")
        head=(p["head"].get("ref"),p["head"].get("sha"))
        if number in SUPERSEDED and not p.get("merged_at") and head==SUPERSEDED[number]:
            verified.add(head)
        elif number in ADVANCED_MERGED and p.get("merged_at"):
            name,original,merge,tip=ADVANCED_MERGED[number]
            if head==(name,original) and p.get("merge_commit_sha")==merge:
                verified.add((name,tip))
    return verified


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
            if b["name"].startswith(CLEANUP_PREFIXES) and b.get("protected") is False and b["name"] not in active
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
        verified=(name,sha) in superseded
        if not plan([current],pages(root+"/pulls?state=closed&base=main"),pages(root+"/pulls?state=open"),
                    allow_superseded and verified and integrated(root)):
            continue
        ref="refs/heads/"+name
        git("push","--force-with-lease="+ref+":"+sha,"origin",":"+ref)
        print("Deleted verified integrated branch:",name,flush=True)

if __name__=="__main__":
    main()
