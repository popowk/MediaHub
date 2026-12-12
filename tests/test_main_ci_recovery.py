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
