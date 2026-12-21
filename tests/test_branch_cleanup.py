import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"packaging"))
import prune_branches as cleanup


class BranchCleanupTest(unittest.TestCase):
    def test_live_branch_protection_and_sha_rechecked_before_deletion(self):
        name="fix/merged"
        branch={"name":name,"commit":{"sha":"a"*40},"protected":False}
        merged={"merged_at":"yes","head":{"ref":name,"sha":"a"*40,"repo":{"full_name":cleanup.REPO}},
                "base":{"ref":"main","repo":{"full_name":cleanup.REPO}}}
        for live in ([],[{**branch,"protected":True}],
                     [{k:v for k,v in branch.items() if k!="protected"}],
                     [{**branch,"commit":{"sha":"b"*40}}],[branch]):
            with self.subTest(live=live),patch.dict(cleanup.os.environ,{"GITHUB_REPOSITORY":cleanup.REPO}),patch.object(
                    cleanup,"pages",side_effect=[[branch],[merged],[],live]+([[merged],[]] if live==[branch] else [])),patch.object(cleanup,"git") as git:
                cleanup.main()
                if live==[branch]:
                    git.assert_called_once_with("push","--force-with-lease=refs/heads/"+name+":"+"a"*40,"origin",":refs/heads/"+name)
                else:
                    git.assert_not_called()

    def test_new_open_pr_prevents_deletion(self):
        name="fix/merged"
        branch={"name":name,"commit":{"sha":"a"*40},"protected":False}
        merged={"merged_at":"yes","head":{"ref":name,"sha":"a"*40,"repo":{"full_name":cleanup.REPO}},
                "base":{"ref":"main","repo":{"full_name":cleanup.REPO}}}
        with patch.dict(cleanup.os.environ,{"GITHUB_REPOSITORY":cleanup.REPO}),patch.object(
                cleanup,"pages",side_effect=[[branch],[merged],[],[branch],[merged],[merged]]),patch.object(cleanup,"git") as git:
            cleanup.main()
            git.assert_not_called()

    def test_explicit_superseded_branch_requires_exact_closed_pr(self):
        number=28
        name,sha=cleanup.SUPERSEDED[number]
        branch={"name":name,"commit":{"sha":sha},"protected":False}
        pr={"number":number,"state":"closed","merged_at":None,"user":{"login":"popowk"},
            "head":{"ref":name,"sha":sha,"repo":{"full_name":cleanup.REPO}},
            "base":{"ref":"main","repo":{"full_name":cleanup.REPO}}}
        self.assertEqual(cleanup.plan([branch],[pr],[]),[])
        self.assertEqual(cleanup.plan([branch],[pr],[],True),[(name,sha)])
        self.assertEqual(cleanup.plan([branch],[pr],[pr],True),[])
        self.assertEqual(cleanup.plan([{**branch,"protected":True}],[pr],[],True),[])
        self.assertEqual(cleanup.plan([{**branch,"commit":{"sha":"a"*40}}],[pr],[],True),[])
        self.assertEqual(cleanup.plan([branch],[{**pr,"number":9}],[],True),[])
        self.assertEqual(cleanup.plan([branch],[{**pr,"user":{"login":"other"}}],[],True),[])

    def test_superseded_branch_requires_live_integration_proof(self):
        number=28
        name,sha=cleanup.SUPERSEDED[number]
        branch={"name":name,"commit":{"sha":sha},"protected":False}
        pr={"number":number,"state":"closed","merged_at":None,"user":{"login":"popowk"},
            "head":{"ref":name,"sha":sha,"repo":{"full_name":cleanup.REPO}},
            "base":{"ref":"main","repo":{"full_name":cleanup.REPO}}}
        for proof,expected in [([False],False),([True,False],False),([True,True],True)]:
            with self.subTest(proof=proof),patch.dict(cleanup.os.environ,{"GITHUB_REPOSITORY":cleanup.REPO}),patch.object(
                    cleanup,"pages",side_effect=[[branch],[pr],[]]+([[branch],[pr],[]] if proof[0] else [])),patch.object(
                    cleanup,"integrated",side_effect=proof),patch.object(cleanup,"git") as git:
                cleanup.main()
                if expected:
                    git.assert_called_once_with("push","--force-with-lease=refs/heads/"+name+":"+sha,"origin",":refs/heads/"+name)
                else:
                    git.assert_not_called()

    def test_superseded_allowlist_contains_full_commit_hashes(self):
        for number,(name,sha) in cleanup.SUPERSEDED.items():
            with self.subTest(pr=number):
                self.assertTrue(name.startswith(cleanup.CLEANUP_PREFIXES))
                self.assertRegex(sha,r"^[0-9a-f]{40}$")
        self.assertEqual(cleanup.SUPERSEDED[37],
                         ("fix/resume-interrupted-update-download",
                          "168f3be0bbd6cbb31cf9433c41fc25a323a21082"))

    def test_followup_integration_allowlist_is_exact(self):
        self.assertEqual(cleanup.INTEGRATION_SHA,
                         "e41a2cb315a49147cff8f230010fa3598b959591")
        self.assertEqual(cleanup.SUPERSEDED[39],
                         ("fix/xhs-status-request-scope",
                          "567076dea068ce9828178676952d9a512d09027d"))
        self.assertEqual(cleanup.SUPERSEDED[41],
                         ("chore/final-unused-import-cleanup",
                          "b8dd60f84317f980662936552c81b60c1e80e828"))
        self.assertNotIn(19,cleanup.SUPERSEDED)
        self.assertEqual(cleanup.SUPERSEDED[9],("feat/inbox-historical-contacts","41b5a7724abdc780a57eb5f2fa149192e50118a3"))
        self.assertEqual(cleanup.SUPERSEDED[149],("feat/xhs-passive-notification-counts","8ad7de5ce0c31e3b73c31ccd6ccfbdcccdaa09d0"))
        self.assertEqual(cleanup.SUPERSEDED[153],("feat/local-contact-history-current","f92399b855c17a0eac016bf9dc7712eaeb2e4dce"))
        self.assertTrue({26,32}.issubset(cleanup.SUPERSEDED))
        self.assertEqual(cleanup.SUPERSEDED[70],("fix/dm-independent-endpoint-refill","d7671f41920871642b72261c21c4cb59e0917cdc"))
        self.assertTrue({68,69,70,71,72}.issubset(cleanup.SUPERSEDED))

    def test_advanced_merged_branch_requires_exact_original_merge_and_reviewed_tip(self):
        name,original,merge,tip=cleanup.ADVANCED_MERGED[19]
        branch={"name":name,"commit":{"sha":tip},"protected":False}
        pr={"number":19,"state":"closed","merged_at":"yes","merge_commit_sha":merge,
            "user":{"login":"popowk"},"head":{"ref":name,"sha":original,"repo":{"full_name":cleanup.REPO}},
            "base":{"ref":"main","repo":{"full_name":cleanup.REPO}}}
        self.assertEqual(cleanup.plan([branch],[pr],[]),[])
        self.assertEqual(cleanup.plan([branch],[pr],[],True),[(name,tip)])
        self.assertEqual(cleanup.plan([branch],[{**pr,"merge_commit_sha":"a"*40}],[],True),[])
        self.assertEqual(cleanup.plan([{**branch,"commit":{"sha":"b"*40}}],[pr],[],True),[])
        self.assertEqual(cleanup.plan([branch],[pr],[pr],True),[])
