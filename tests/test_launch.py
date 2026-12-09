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
                self.assertEqual(run.call_count,2)
                setup(root,force=True)
                self.assertEqual(run.call_count,4)
                (root/"requirements-optional.txt").write_text("example==2")
                setup(root)
                self.assertEqual(run.call_count,6)
            marker=root/".venv"/".mediahub-install.json"
            self.assertEqual(json.loads(marker.read_text())["fingerprint"],fingerprint(root))
