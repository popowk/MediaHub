import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from launch import setup, python_path, fingerprint


class LaunchTest(unittest.TestCase):
    def test_dependency_setup_and_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"requirements-optional.txt").write_text("example==1")
            python=python_path(root)
            python.parent.mkdir(parents=True)
            python.touch()
            with patch("launch.shutil.which",return_value="git"), patch("launch.subprocess.run") as run:
                self.assertEqual(setup(root),python)
                self.assertEqual(run.call_count,2)
                setup(root)
                self.assertEqual(run.call_count,3)
                setup(root,force=True)
                self.assertEqual(run.call_count,5)
                (root/"requirements-optional.txt").write_text("example==2")
                setup(root)
                self.assertEqual(run.call_count,7)
            marker=root/".venv"/".mediahub-install.json"
            self.assertEqual(json.loads(marker.read_text())["fingerprint"],fingerprint(root))

    def test_cached_environment_with_missing_phone_metadata_is_repaired(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"requirements-optional.txt").write_text("example==1")
            python=python_path(root)
            python.parent.mkdir(parents=True)
            python.touch()
            marker=root/".venv"/".mediahub-install.json"
            marker.write_text(json.dumps({"fingerprint":fingerprint(root)}))
            with patch("launch.shutil.which",return_value="git"),patch("launch.subprocess.run") as run:
                run.side_effect=[subprocess.CalledProcessError(1,["probe"]),None,None]
                self.assertEqual(setup(root),python)
                self.assertEqual(run.call_count,3)
                self.assertIn("require_phone_metadata",run.call_args_list[2].args[0][-1])

    def test_invalid_install_marker_is_repaired_without_crash(self):
        for invalid in ("[]","null","not-json"):
            with self.subTest(invalid=invalid),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                (root/"requirements-optional.txt").write_text("example==1")
                python=python_path(root)
                python.parent.mkdir(parents=True)
                python.touch()
                marker=root/".venv"/".mediahub-install.json"
                marker.write_text(invalid)
                with patch("launch.shutil.which",return_value="git"),patch("launch.subprocess.run") as run:
                    self.assertEqual(setup(root),python)
                    self.assertEqual(run.call_count,2)
                self.assertEqual(json.loads(marker.read_text())["fingerprint"],fingerprint(root))

    def test_new_environment_never_trusts_old_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"requirements-optional.txt").write_text("example==1")
            python=python_path(root)
            python.parent.mkdir(parents=True)
            marker=root/".venv"/".mediahub-install.json"
            marker.write_text(json.dumps({"fingerprint":fingerprint(root)}))
            with patch("launch.shutil.which",return_value="git"),patch("launch.venv.EnvBuilder") as builder,patch("launch.subprocess.run") as run:
                self.assertEqual(setup(root),python)
                builder.return_value.create.assert_called_once_with(root/".venv")
                self.assertEqual(run.call_count,2)
                self.assertIn("install",run.call_args_list[0].args[0])
