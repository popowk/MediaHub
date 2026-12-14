import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"packaging"))
from build_source import build,RUNTIME_ROOTS


class SourcePayloadTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git") and (ROOT/".git").exists(),"requires source checkout")
    def test_release_archive_contains_runtime_only_and_complete_manifest(self):
        sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
        with tempfile.TemporaryDirectory() as tmp:
            archive=build(Path(tmp)/"mediahub-source.zip","v0.1.999-dev",sha)
            with zipfile.ZipFile(archive) as z:
                names={i.filename for i in z.infolist() if not i.is_dir()}
                self.assertTrue(set(RUNTIME_ROOTS[:-1]).issubset(names))
                self.assertIn("mediahub/workbench.html",names)
                self.assertIn("mediahub/app.ico",names)
                for name in ("workbench.css","workbench-core.js","workbench-inbox.js","workbench-views.js","workbench_page.py"):
                    self.assertIn("mediahub/"+name,names)
                self.assertIn("mediahub/install_update.py",names)
                self.assertIn("mediahub/native_transport.js",names)
                self.assertFalse(any(n.startswith(("tests/","packaging/",".github/")) for n in names))
                marker=json.loads(z.read("release-info.json"))
                self.assertEqual(marker["sha"],sha)
                self.assertEqual(set(marker["managed_files"]),names-{"release-info.json"})
                for name,digest in marker["managed_files"].items():
                    self.assertEqual(hashlib.sha256(z.read(name)).hexdigest(),digest)
