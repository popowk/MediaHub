import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"packaging"))
from prune_artifacts import candidates, matches, protected_shas


class ArtifactCleanupTests(unittest.TestCase):
    def test_only_known_completed_superseded_artifacts(self):
        def run(i,sha=None,path=".github/workflows/ci.yml",status="completed"):
            return {"id":i,"run_number":i,"path":path,"status":status,
                    "head_sha":sha or str(i),"head_repository":{"id":42}}
        def artifact(i,r,name="workbench-preview",**kw):
            return {"id":i,"name":name,"expired":False,"created_at":str(i),
                    "workflow_run":{"id":r["id"],"head_sha":r["head_sha"],
                    "repository_id":42,"head_repository_id":42},**kw}
        old,protected,latest,latest2,active,foreign=[run(i) for i in range(1,7)]
        active["status"]="in_progress"
        foreign["head_repository"]["id"]=99
        foreign["run_number"]=0
        unknown=run(8,path=".github/workflows/unknown.yml")
        rows=[artifact(1,old),artifact(2,protected),artifact(3,latest),artifact(4,latest2),
              artifact(5,active),artifact(6,foreign),artifact(7,unknown),
              artifact(8,old,"user-upload")]
        self.assertEqual([a["id"] for a in candidates(rows,[old,protected,latest,latest2,active,foreign,unknown],42,{"2"})],[1])
        self.assertFalse(matches({**rows[0],"workflow_run":{**rows[0]["workflow_run"],"head_sha":"changed"}},old,42,set()))
        self.assertFalse(matches(rows[0],{**old,"status":"in_progress"},42,set()))

    def test_protect_releases_branches_and_open_prs(self):
        self.assertEqual(protected_shas([{"target_commitish":"release"}],
            [{"commit":{"sha":"branch"}}],[{"head":{"sha":"draft"}}]),
            {"release","branch","draft"})
