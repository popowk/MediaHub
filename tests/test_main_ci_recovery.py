"""Regression tests for interrupted default-branch CI recovery."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"packaging"))
import auto_merge as merge


class MainRecoveryTests(unittest.TestCase):
    def run_info(self, **updates):
        return {"id":41,"head_sha":"current","head_branch":"main","event":"workflow_dispatch",
                "status":"completed","conclusion":"failure","run_number":3,"run_attempt":1,**updates}

    def jobs(self, failed="cancelled"):
        return [{"status":"completed","conclusion":failed,"name":"test (macos-15)"},
                {"status":"completed","conclusion":"success","name":"test (windows-latest)"},
                {"status":"completed","conclusion":"success","name":"browser"},
                {"status":"completed","conclusion":"skipped","name":"publish-dispatch"}]

    def test_cancelled_matrix_job_with_aggregate_failure_can_recover(self):
        with patch.object(merge,"run_jobs",return_value=self.jobs()) as jobs:
            self.assertEqual(merge.recoverable_main_run([self.run_info()],"current"),41)
            jobs.assert_called_once_with(41,1)

    def test_failed_test_or_failed_step_cannot_recover(self):
        for jobs in (self.jobs("failure"),[{"status":"completed","conclusion":"cancelled",
                    "steps":[{"conclusion":"failure"}]}]):
            with patch.object(merge,"run_jobs",return_value=jobs):
                self.assertIsNone(merge.recoverable_main_run([self.run_info()],"current"))

    def test_stale_running_or_retried_revision_not_eligible(self):
        with patch.object(merge,"run_jobs") as jobs:
            for updates in ({"head_sha":"old"},{"head_branch":"fix/a"},{"event":"pull_request"},
                            {"run_attempt":2},{"status":"in_progress"},{"conclusion":"success"}):
                self.assertIsNone(merge.recoverable_main_run([self.run_info(**updates)],"current"))
            self.assertIsNone(merge.recoverable_main_run([self.run_info(),
                self.run_info(run_number=4,status="queued")],"current"))
            jobs.assert_not_called()

    def test_recovery_is_woken_by_interrupted_workflow(self):
        workflow=(Path(__file__).resolve().parents[1]/".github"/"workflows"/"auto-merge.yml").read_text(encoding="utf-8")
        self.assertIn('["success","failure","cancelled","timed_out","stale"]',workflow)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository",workflow)
        self.assertIn("github.event.workflow_run.head_branch == 'main'",workflow)
        self.assertIn("ref: main",workflow)
        self.assertIn("python packaging/auto_merge.py",workflow)

    def test_all_matrix_jobs_cancelled_can_recover_once(self):
        jobs=[{**job,"conclusion":"cancelled"} for job in self.jobs()]
        with patch.object(merge,"run_jobs",return_value=jobs):
            self.assertEqual(merge.recoverable_main_run([self.run_info(conclusion="cancelled")],"current"),41)
            self.assertIsNone(merge.recoverable_main_run([self.run_info(conclusion="cancelled",run_attempt=2)],"current"))


class DispatchTests(unittest.TestCase):
    def check_dispatch(self, runs, *, event="workflow_run", parent=None, refs=None):
        with patch.dict(merge.os.environ,{"GITHUB_EVENT_NAME":event}), \
             patch.object(merge,"api",side_effect=[{"object":{"sha":x}} for x in (refs or ["new"]*4)]), \
             patch.object(merge,"ci_runs",side_effect=runs), patch.object(merge.time,"sleep"), \
             patch.object(merge.subprocess,"run") as run:
            sent=merge.dispatch_if_missing("new",parent=parent)
            self.assertEqual(run.call_count,int(sent))
            return run.call_args

    def test_late_push_and_existing_runs_are_not_dispatched(self):
        for status in ("queued","in_progress","completed"):
            for event in ("push","workflow_dispatch"):
                row=dict(event=event,head_branch="main",status=status,conclusion="failure")
                self.assertIsNone(self.check_dispatch([[],[],[row]],event="schedule"))
                self.assertIsNone(self.check_dispatch([[row]],parent="previous"))

    def test_workflow_completion_waits_even_when_index_is_still_empty(self):
        self.assertIsNone(self.check_dispatch([[],[],[]]))

    def test_ref_advance_aborts_even_after_last_lookup(self):
        self.assertIsNone(self.check_dispatch([[],[],[]],parent="previous",refs=["new"]*3+["next"]))

    def test_scheduled_recovery_and_token_merge_dispatch_once(self):
        args=self.check_dispatch([[],[],[]],event="schedule")
        self.assertEqual(args.args[0][-2:],["--ref","main"])
        args=self.check_dispatch([[],[],[]],parent="previous")
        self.assertEqual(args.args[0][-2:],["-f","merge_parent=previous"])

    def test_main_observes_push_after_initial_empty_index(self):
        push=dict(event="push",head_branch="main",head_sha="new",status="queued")
        with patch.dict(merge.os.environ,{"GITHUB_REPOSITORY":merge.REPO,"GITHUB_EVENT_NAME":"workflow_run"}), \
             patch.object(merge,"api",return_value={"object":{"sha":"new"}}), \
             patch.object(merge,"ci_runs",side_effect=[[],[push]]) as lookup, \
             patch.object(merge.subprocess,"run") as run:
            merge.main()
            self.assertEqual(lookup.call_count,2)
            run.assert_not_called()

    def test_main_push_and_dispatch_share_one_concurrency_group(self):
        workflow=(Path(__file__).resolve().parents[1]/".github"/"workflows"/"ci.yml").read_text(encoding="utf-8")
        self.assertIn("group: core-ci-${{ github.ref }}\n",workflow)
        self.assertIn("cancel-in-progress: true",workflow)
