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
