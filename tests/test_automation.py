import sys
from pathlib import Path
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"packaging"))
import auto_merge as a
import prune_branches as b

def pr(n=1,head="fix/a",sha="a",**kw):
    return {"number":n,"state":"open","draft":False,"user":{"login":"popowk"},
            "head":{"ref":head,"sha":sha,"repo":{"full_name":a.REPO}},
            "base":{"ref":"main","repo":{"full_name":a.REPO}},"labels":[],**kw}

class AutomationTest(unittest.TestCase):
    @patch.object(a.time,"sleep")
    def test_concurrent_merge_exact_head_only(self,sleep):
        import subprocess
        failed=subprocess.CalledProcessError(1,["gh","api"])
        merged=pr(merged=True,merge_commit_sha="merged")
        with patch.object(a,"api",side_effect=[failed,pr(),merged]) as api:
            self.assertIsNone(a.merge_current("repos/"+a.REPO,1,"a"))
            self.assertEqual([x.args[0].endswith("/merge") for x in api.call_args_list],[True,False,False])
        for invalid in (pr(sha="changed",merged=True,merge_commit_sha="merged"),pr(),
                        pr(merged=False,merge_commit_sha="test-ref"),pr(merged=True)):
            with patch.object(a,"api",side_effect=[failed,invalid,invalid,invalid]) as api:
                with self.assertRaises(subprocess.CalledProcessError):
                    a.merge_current("repos/"+a.REPO,1,"a")
                self.assertEqual(sum("PUT" in x.args for x in api.call_args_list),1)
        with patch.object(a,"api",return_value={"merged":True,"sha":"ours"}) as api:
            self.assertEqual(a.merge_current("repos/"+a.REPO,1,"a")["sha"],"ours")
            api.assert_called_once()

    def test_trusted_and_held(self):
        self.assertTrue(a.eligible(pr()))
        self.assertTrue(a.eligible(pr(head="refactor/tested")))
        self.assertTrue(a.eligible(pr(head="perf/tested")))
        self.assertFalse(a.eligible(pr(head="feature/legacy")))
        self.assertFalse(a.eligible(pr(head="refactor/tested",draft=True)))
        self.assertFalse(a.eligible(pr(head="unknown/tested")))
        self.assertFalse(a.eligible(pr(labels=[{"name":"hold"}])))
        self.assertFalse(a.eligible(pr(user={"login":"other"})))
        self.assertFalse(a.eligible(pr(draft=True)))
    def test_exact_ci_and_base(self):
        run={"event":"pull_request","head_sha":"a","status":"completed","conclusion":"success","run_number":1}
        self.assertTrue(a.tested([run],pr(),"main-sha",True))
        self.assertFalse(a.tested([run],pr(),"main-sha",False))
        self.assertFalse(a.tested([run,{**run,"run_number":2,"conclusion":"failure"}],pr(),"main-sha",True))
        self.assertFalse(a.tested([{**run,"head_sha":"old"}],pr(),"main-sha",True))
    @patch.object(a,"run_jobs",return_value=[{"name":"test (macos-15)","status":"completed","conclusion":"cancelled"}])
    def test_interrupted_pr_ci_recovery_is_bounded_and_current(self,jobs):
        run={"id":123,"event":"pull_request","head_sha":"a","status":"completed",
             "conclusion":"cancelled","run_number":1,"run_attempt":1}
        self.assertEqual(a.recoverable_pr_run([run],pr(),"main",True),123)
        self.assertIsNone(a.recoverable_pr_run([run],pr(),"main",False))
        matching={**run,"pull_requests":[{"number":1,"head":{"sha":"a"},"base":{"sha":"main"}}]}
        self.assertEqual(a.recoverable_pr_run([matching],pr(),"main"),123)
        for change in ({"conclusion":"success"},{"status":"queued"},
                       {"run_attempt":2},{"head_sha":"old"},{"event":"push"},{"id":None}):
            with self.subTest(change=change):
                self.assertIsNone(a.recoverable_pr_run([{**run,**change}],pr(),"main",True))
        self.assertIsNone(a.recoverable_pr_run([run,{**run,"id":124,"run_number":2,
                                                    "status":"in_progress"}],pr(),"main",True))
        self.assertFalse(a.tested([run],pr(),"main",True))
        self.assertEqual(a.recoverable_pr_run([{**run,"conclusion":"failure"}],pr(),"main",True),123)
        jobs.return_value=[{"name":"browser","status":"completed","conclusion":"failure"}]
        self.assertIsNone(a.recoverable_pr_run([{**run,"conclusion":"failure"}],pr(),"main",True))
        self.assertIsNone(a.recoverable_pr_run([run],pr(),"main",True))

    def test_mixed_matrix_cancellation_is_not_a_test_failure(self):
        green={"name":"browser","status":"completed","conclusion":"success"}
        cancelled={"name":"test (macos-15)","status":"completed","conclusion":"cancelled"}
        windows={**green,"name":"test (windows-latest)"}
        dispatch={"name":"publish-dispatch","status":"completed","conclusion":"skipped"}
        self.assertTrue(a.interrupted_jobs([green,windows,cancelled,dispatch]))
        self.assertFalse(a.interrupted_jobs([]))
        self.assertFalse(a.interrupted_jobs([green,windows,dispatch]))
        for job in ({**green,"conclusion":"failure"},
                    {**cancelled,"steps":[{"conclusion":"failure"}]},
                    {**cancelled,"status":"in_progress"},
                    {**windows,"conclusion":"skipped"}):
            with self.subTest(job=job):
                self.assertFalse(a.interrupted_jobs([green,cancelled,job,dispatch]))

    def test_only_unchanged_merged_branches(self):
        branches=[{"name":"fix/a","commit":{"sha":"a"},"protected":False},
                  {"name":"fix/b","commit":{"sha":"new"},"protected":False},
                  {"name":"main","commit":{"sha":"a"},"protected":False}]
        closed=[pr(1,merged_at="yes"),pr(2,"fix/b","old",merged_at="yes")]
        self.assertEqual(b.plan(branches,closed,[]),[("fix/a","a")])
        self.assertEqual(b.plan(branches,closed,[pr()]),[])
    def test_cleanup_legacy_performance_and_reviewed_superseded_heads(self):
        branches=[{"name":name,"commit":{"sha":sha},"protected":False}
                  for name,sha in (("perf/tested","perf"),("feature/legacy","legacy"),
                                   ("feat/inbox-historical-contacts",b.SUPERSEDED[9][1]),
                                   ("feat/xhs-passive-notification-counts","changed"),
                                   ("feature/unreviewed","unmerged"))]
        closed=[pr(1,"perf/tested","perf",state="closed",merged_at="yes"),
                pr(2,"feature/legacy","legacy",state="closed",merged_at="yes"),
                pr(9,*b.SUPERSEDED[9],state="closed"),
                pr(149,*b.SUPERSEDED[149],state="closed"),
                pr(3,"feature/unreviewed","unmerged",state="closed")]
        self.assertEqual(b.plan(branches,closed,[]),
                         [("perf/tested","perf"),("feature/legacy","legacy")])
        self.assertEqual(b.plan(branches,closed,[],allow_superseded=True),
                         [("perf/tested","perf"),("feature/legacy","legacy"),b.SUPERSEDED[9]])
        branches[0]["protected"]=True
        self.assertEqual(b.plan(branches,closed,[pr(10,"feature/legacy","legacy")],allow_superseded=True),
                         [b.SUPERSEDED[9]])

    def test_main_dispatch_recovery_state(self):
        self.assertEqual(a.main_ci_state([]),"missing")
        self.assertEqual(a.main_ci_state([{"head_branch":"main","event":"workflow_dispatch","status":"completed","conclusion":"success"}]),"success")

    def test_release_recovery_deduplicates_exact_complete_revision(self):
        from release_ready import needs_release
        from prune_releases import REQUIRED
        assets=[{"name":name,"state":"uploaded","size":1,"digest":"sha256:"+"a"*64} for name in REQUIRED]
        release={"id":1,"target_commitish":"sha","tag_name":"v0.1.541-dev","draft":False,
                 "prerelease":True,"published_at":"2026-12-11","assets":assets}
        self.assertFalse(needs_release([release],"sha"))
        self.assertTrue(needs_release([release],"different"))
        self.assertTrue(needs_release([{**release,"draft":True}],"sha"))
        self.assertTrue(needs_release([{**release,"assets":[]}],"sha"))
        self.assertTrue(needs_release([release],"sha","v0.2.0"))
        stable={**release,"tag_name":"v0.2.0","prerelease":False}
        self.assertFalse(needs_release([stable],"sha","v0.2.0"))


    def test_cancelled_main_ci_is_recovered_without_bypassing_failed_tests(self):
        run={"id":123,"head_sha":"main","head_branch":"main","event":"push",
             "status":"completed","conclusion":"cancelled","run_attempt":1}
        jobs=[{"name":"test (macos-15)","status":"completed","conclusion":"cancelled"},
              {"name":"test (windows-latest)","status":"completed","conclusion":"success"},
              {"name":"browser","status":"completed","conclusion":"success"}]
        for conclusion in ("cancelled","timed_out","stale","failure"):
            for genuine_failure in (False,True):
                with self.subTest(conclusion=conclusion,genuine_failure=genuine_failure), patch.dict(a.os.environ,{"GITHUB_REPOSITORY":a.REPO}), patch.object(a,"api",return_value={"object":{"sha":"main"}}), patch.object(a,"ci_runs",return_value=[{**run,"conclusion":conclusion}]), patch.object(a,"run_jobs",return_value=jobs+([{"status":"completed","conclusion":"failure"}] if genuine_failure else [])), patch.object(a,"dispatch_if_missing") as dispatch, patch.object(a.subprocess,"run") as rerun:
                    a.main()
                    dispatch.assert_not_called()
                    if genuine_failure:
                        rerun.assert_not_called()
                    else:
                        rerun.assert_called_once_with(["gh","run","rerun","123","--failed","--repo",a.REPO],check=True)
        with patch.dict(a.os.environ,{"GITHUB_REPOSITORY":a.REPO}), patch.object(a,"api",return_value={"object":{"sha":"main"}}), patch.object(a,"ci_runs",return_value=[{**run,"run_attempt":2}]), patch.object(a,"run_jobs") as inspect, patch.object(a,"dispatch_if_missing") as dispatch, patch.object(a.subprocess,"run") as rerun:
            a.main()
            inspect.assert_not_called()
            dispatch.assert_not_called()
            rerun.assert_not_called()


    def test_cancelled_duplicate_does_not_hide_success_or_failure(self):
        green={"head_branch":"main","event":"workflow_dispatch","status":"completed","conclusion":"success","run_number":1}
        cancelled={**green,"event":"push","conclusion":"cancelled","run_number":3}
        failed={**green,"conclusion":"failure","run_number":2}
        running={**green,"status":"in_progress","conclusion":None,"run_number":2}
        self.assertEqual(a.main_ci_state([green,cancelled]),"success")
        self.assertEqual(a.main_ci_state([green,failed,cancelled]),"failure")
        self.assertEqual(a.main_ci_state([green,running,cancelled]),"running")
        self.assertEqual(a.main_ci_state([cancelled]),"cancelled")
        self.assertEqual(a.main_ci_state([green,{**green,"head_branch":"feature","conclusion":"failure","run_number":4}]),"success")
