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

    def test_obsolete_manifest_files_and_local_changes(self):
        import hashlib
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"mediahub").mkdir()
            old={"mediahub/obsolete.py":b"VALUE=1","mediahub/modified.py":b"VALUE=2","start.sh":b"#!/bin/sh\n"}
            for name,raw in old.items():
                (root/name).write_bytes(raw)
            (root/"mediahub/modified.py").write_bytes(b"locally edited")
            (root/"mediahub/unknown.py").write_bytes(b"local")
            if os.name!="nt":
                (root/"start.sh").chmod(0o755)
            (root/"release-info.json").write_text(json.dumps({"managed_files":{k:hashlib.sha256(v).hexdigest() for k,v in old.items()}}))
            archive=root/"download.zip"
            new={"bootstrap.py":b"print('new')","mediahub/__init__.py":b"","start.sh":b"#!/bin/sh\nexit 0\n"}
            marker={"tag":"v0.2.0","sha":"a"*40,"managed_files":{k:hashlib.sha256(v).hexdigest() for k,v in new.items()}}
            with zipfile.ZipFile(archive,"w") as z:
                for name,raw in new.items():
                    z.writestr(name,raw)
                z.writestr("release-info.json",json.dumps(marker))
            with patch("mediahub.install_update.verify",return_value=marker):
                ident=install(root,archive)
            self.assertFalse((root/"mediahub/obsolete.py").exists())
            self.assertEqual((root/"mediahub/modified.py").read_bytes(),b"locally edited")
            self.assertTrue((root/"mediahub/unknown.py").exists())
            restore(root,root/"data"/"rollbacks"/ident)
            self.assertEqual((root/"mediahub/obsolete.py").read_bytes(),old["mediahub/obsolete.py"])
            self.assertEqual((root/"start.sh").read_bytes(),old["start.sh"])
            if os.name!="nt":
                self.assertEqual((root/"start.sh").stat().st_mode & 0o777,0o755)

    def test_manifest_update_skips_identical_files_and_rolls_back_changed_only(self):
        import hashlib
        import os
        from mediahub.install_update import atomic_write
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"mediahub").mkdir()
            unchanged=root/"mediahub"/"__init__.py"
            unchanged.write_bytes(b"VALUE=1")
            (root/"bootstrap.py").write_bytes(b"print('old')")
            (root/"start.sh").write_bytes(b"#!/bin/sh\\n")
            if os.name!="nt":
                (root/"start.sh").chmod(0o644)
            initial_stat=unchanged.stat()
            new={"bootstrap.py":b"print('new')","mediahub/__init__.py":b"VALUE=1",
                 "start.sh":b"#!/bin/sh\\n"}
            marker={"tag":"v0.2.0","sha":"a"*40,
                    "managed_files":{k:hashlib.sha256(v).hexdigest() for k,v in new.items()}}
            archive=root/"download.zip"
            with zipfile.ZipFile(archive,"w") as z:
                for name,raw in new.items():
                    z.writestr(name,raw)
                z.writestr("release-info.json",json.dumps(marker))
            with patch("mediahub.install_update.verify",return_value=marker), patch(
                    "mediahub.install_update.atomic_write",wraps=atomic_write) as write:
                ident=install(root,archive)
                self.assertNotIn(unchanged,[call.args[0] for call in write.call_args_list])
            folder=root/"data"/"rollbacks"/ident
            journal=json.loads((folder/"journal.json").read_text(encoding="utf-8"))
            names={entry["name"] for entry in journal["files"]}
            self.assertNotIn("mediahub/__init__.py",names)
            self.assertIn("bootstrap.py",names)
            self.assertIn("release-info.json",names)
            if os.name!="nt":
                self.assertIn("start.sh",names)
                self.assertEqual((root/"start.sh").stat().st_mode & 0o777,0o755)
            restore(root,folder)
            self.assertEqual((root/"bootstrap.py").read_bytes(),b"print('old')")
            self.assertEqual(unchanged.stat().st_mtime_ns,initial_stat.st_mtime_ns)
            if os.name!="nt":
                self.assertEqual((root/"start.sh").stat().st_mode & 0o777,0o644)

    def test_invalid_destination_preflight_does_not_create_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"bootstrap.py").mkdir()
            archive=root/"download.zip"
            marker=make_archive(archive)
            with patch("mediahub.install_update.verify",return_value=marker), patch("mediahub.install_update.backup") as save:
                with self.assertRaisesRegex(ValueError,"not a regular file"):
                    install(root,archive)
                save.assert_not_called()
            self.assertEqual(list((root/"data"/"rollbacks").iterdir()),[])
            self.assertTrue((root/"bootstrap.py").is_dir())

    def test_invalid_manifest_preflight_does_not_create_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            archive=root/"download.zip"
            marker=make_archive(archive)
            marker["managed_files"]={"bootstrap.py":"a"*64}
            with patch("mediahub.install_update.verify",return_value=marker), patch("mediahub.install_update.backup") as save:
                with self.assertRaisesRegex(ValueError,"manifest mismatch"):
                    install(root,archive)
                save.assert_not_called()
            self.assertEqual(list((root/"data"/"rollbacks").iterdir()),[])
