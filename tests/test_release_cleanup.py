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

    def test_retained_tag_must_match_published_sha(self):
        from unittest.mock import patch
        release={**item(1,"v0.1.195-dev","2026-12-08"),"target_commitish":"a"*40}
        name=release["tag_name"]
        with patch.object(prune,"git",return_value="b"*40),patch.object(prune,"tag_commit",return_value="a"*40):
            self.assertEqual(prune.retained_commit(release,{name:"b"*40}),"a"*40)
            with self.assertRaises(RuntimeError):
                prune.retained_commit(release,{})
            with self.assertRaises(RuntimeError):
                prune.retained_commit(release,{name:"c"*40})
            with self.assertRaises(RuntimeError):
                prune.retained_commit({**release,"target_commitish":"main"},{name:"b"*40})

    def test_cleanup_preserves_old_release_if_retained_tag_unverified(self):
        from unittest.mock import patch
        old=item(1,"v0.1.194-dev","2026-12-07")
        new={**item(2,"v0.1.195-dev","2026-12-08"),"target_commitish":"a"*40}
        with patch.dict(prune.os.environ,{"GITHUB_REPOSITORY":prune.REPO}),patch.object(
                prune,"api",side_effect=[[[old,new]],new]) as api,patch.object(prune,"tag_snapshot",return_value={}):
            with self.assertRaises(RuntimeError):
                prune.main()
            self.assertFalse(any("DELETE" in c.args for c in api.call_args_list))

    def test_cleanup_preserves_divergent_release(self):
        from unittest.mock import patch
        old=item(1,"v0.1.194-dev","2026-12-07")
        new={**item(2,"v0.1.195-dev","2026-12-08"),"target_commitish":"a"*40}
        tags={old["tag_name"]:"b"*40,new["tag_name"]:"a"*40}
        def git(*args):
            if args[0]=="ls-remote":
                return tags[args[-1].removeprefix("refs/tags/")]+"\t"+args[-1]
            return tags[args[-1].removeprefix("refs/tags/")]
        with patch.dict(prune.os.environ,{"GITHUB_REPOSITORY":prune.REPO}),patch.object(
                prune,"api",side_effect=[[[old,new]],new,new,old]) as api,patch.object(
                prune,"tag_snapshot",return_value=tags),patch.object(prune,"git",side_effect=git),patch.object(
                prune,"tag_commit",side_effect=lambda name:tags[name]),patch.object(
                prune,"ancestor",return_value=False),patch.object(prune,"prune_tags") as cleanup:
            prune.main()
            self.assertFalse(any("DELETE" in c.args for c in api.call_args_list))
            cleanup.assert_called_once_with(f"repos/{prune.REPO}/releases",[new],{})

    def test_only_exact_obsolete_draft_is_eligible(self):
        ident,(tag,sha,updated)=next(iter(prune.OBSOLETE_DRAFTS.items()))
        old={**item(ident,tag,None,draft=True),"target_commitish":sha,"updated_at":updated}
        self.assertTrue(prune.obsolete_draft(old))
        for altered in ({"id":1},{"tag_name":"v0.1.509-dev"},{"target_commitish":"b"*40},
                        {"updated_at":"later"},{"draft":False},{"published_at":"published"}):
            self.assertFalse(prune.obsolete_draft({**old,**altered}))

    def test_obsolete_draft_cleanup_requires_verified_newer_release(self):
        from unittest.mock import patch
        ident,(tag,sha,updated)=next(iter(prune.OBSOLETE_DRAFTS.items()))
        old={**item(ident,tag,None,draft=True),"target_commitish":sha,"updated_at":updated}
        new={**item(2,"v0.1.589-dev","2026-12-13"),"target_commitish":"a"*40}
        tags={new["tag_name"]:"a"*40}
        path=f"repos/{prune.REPO}/releases"
        def git(*args):
            ref=args[-1]
            return tags[new["tag_name"]]+"\t"+ref if ref.endswith(new["tag_name"]) else ""
        for candidate,current,ancestry,expected in [
                (old,new,True,True),(old,new,False,False),
                ({**old,"updated_at":"later"},new,True,False),
                (old,{**new,"assets":[]},True,False)]:
            with self.subTest(expected=expected),patch.object(prune,"api",side_effect=[candidate,current,None]) as api,patch.object(
                    prune,"git",side_effect=git),patch.object(prune,"ancestor",return_value=ancestry):
                self.assertEqual(prune.prune_obsolete_draft(path,old,new,tags,"a"*40),expected)
                deletes=[c for c in api.call_args_list if "DELETE" in c.args]
                self.assertEqual(len(deletes),int(expected))
