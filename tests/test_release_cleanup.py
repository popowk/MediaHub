import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "mediahub_prune_releases", Path(__file__).resolve().parents[1]/"packaging"/"prune_releases.py")
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)


def item(ident,tag,date,dev=True,complete=True,draft=False):
    assets=[{"name":name,"state":"uploaded","size":1,"digest":"sha256:"+"a"*64}
            for name in sorted(prune.REQUIRED)]
    if not complete:
        assets.pop()
    return {"id":ident,"tag_name":tag,"published_at":date,"prerelease":dev,
            "draft":draft,"assets":assets}


class ReleaseCleanupTest(unittest.TestCase):
    def test_only_older_releases_in_each_channel(self):
        releases=[
            item(1,"v0.1.0-dev.111111111111","2026-12-01"),
            item(2,"v0.1.0-dev.222222222222","2026-12-02",complete=False),
            item(3,"v0.1.0-dev.333333333333","2026-12-03"),
            item(4,"v0.1.0-dev.444444444444","2026-12-04",complete=False),
            item(5,"v0.2.0","2026-12-02",dev=False),
            item(6,"v0.1.0","2026-12-05",dev=False),
            item(7,"v0.3.0","2026-12-05",dev=False,complete=False),
            item(8,"unrelated","2026-12-01"),
            item(9,"v0.1.0-dev.999999999999","2026-12-01",draft=True),
        ]
        keep,remove=prune.cleanup_plan(releases)
        self.assertEqual({r["id"] for r in keep},{3,5})
        self.assertEqual({r["id"] for r in remove},{1,2,6})

    def test_no_complete_release_no_removal(self):
        self.assertEqual(prune.cleanup_plan([
            item(1,"v0.1.0-dev.111111111111","2026-12-01",complete=False)]),([],[]))

    def test_invalid_digest_is_not_complete(self):
        r=item(1,"v0.1.0-dev.111111111111","2026-12-01")
        r["assets"][0]["digest"]=None
        self.assertFalse(prune.complete(r))

    def test_numeric_dev_versions_sort_before_legacy_by_version(self):
        legacy=item(1,"v0.1.0-dev.111111111111","2026-12-09")
        new=item(2,"v0.1.195-dev","2026-12-08")
        keep,remove=prune.cleanup_plan([legacy,new])
        self.assertEqual([r["id"] for r in keep],[2])
        self.assertEqual([r["id"] for r in remove],[1])
        self.assertTrue(prune.is_generated_dev(legacy["tag_name"],"1"*40))
        self.assertFalse(prune.is_generated_dev(legacy["tag_name"],"2"*40))
        self.assertTrue(prune.is_generated_dev(new["tag_name"],"2"*40))
        self.assertFalse(prune.is_generated_dev("v0.1.195","2"*40))
