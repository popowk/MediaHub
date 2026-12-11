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
        self.assertEqual(cleanup.plan([branch],[{**pr,"number":32}],[],True),[])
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
