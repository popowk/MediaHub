import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from mediahub.install_update import install, restore, verify
from mediahub.instance import instance_lock


def make_archive(path):
    marker={"tag":"v0.2.0","sha":"a"*40}
    with zipfile.ZipFile(path,"w") as z:
        z.writestr("bootstrap.py","print('new')")
        z.writestr("mediahub/__init__.py","VERSION='new'")
        z.writestr("mediahub/new.py","VALUE=1")
        z.writestr("release-info.json",json.dumps(marker))
    return marker


class InstallTest(unittest.TestCase):
    def test_update_and_rollback_preserve_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"mediahub").mkdir()
            (root/"data").mkdir()
            (root/"bootstrap.py").write_text("print('old')",encoding="utf-8")
            (root/"mediahub"/"__init__.py").write_text("VERSION='old'",encoding="utf-8")
            (root/"data"/"keep.txt").write_text("private",encoding="utf-8")
            (root/".upstream").mkdir()
            (root/".upstream"/"keep.txt").write_text("upstream",encoding="utf-8")
            archive=root/"download.zip"
            marker=make_archive(archive)
            with patch("mediahub.install_update.verify",return_value=marker):
                ident=install(root,archive)
            self.assertEqual((root/"bootstrap.py").read_text(encoding="utf-8"),"print('new')")
            self.assertEqual((root/"data"/"keep.txt").read_text(encoding="utf-8"),"private")
            self.assertTrue((root/"mediahub"/"new.py").exists())
            restore(root,root/"data"/"rollbacks"/ident)
            self.assertEqual((root/"bootstrap.py").read_text(encoding="utf-8"),"print('old')")
            self.assertFalse((root/"mediahub"/"new.py").exists())
            self.assertEqual((root/".upstream"/"keep.txt").read_text(encoding="utf-8"),"upstream")
            self.assertFalse((root/"release-info.json").exists())

    def test_failed_smoke_test_restores_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"bootstrap.py").write_text("old",encoding="utf-8")
            archive=root/"download.zip"
            marker=make_archive(archive)
            with patch("mediahub.install_update.verify",return_value=marker), patch(
                    "mediahub.install_update.subprocess.run",side_effect=subprocess.CalledProcessError(1,["test"])):
                with self.assertRaises(subprocess.CalledProcessError):
                    install(root,archive)
            self.assertEqual((root/"bootstrap.py").read_text(encoding="utf-8"),"old")
            self.assertFalse((root/"mediahub"/"new.py").exists())

    def test_lock_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            with instance_lock(directory):
                with self.assertRaises(RuntimeError):
                    with instance_lock(directory):
                        pass
            with instance_lock(directory):
                pass
