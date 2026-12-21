import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from bootstrap import repair_mac_windowing,MAC_WINDOWING_SUFFIX,MAC_WINDOWING_SUFFIX_724
from mediahub import macos_windowing as focus


class MacWindowingTest(unittest.TestCase):
    def test_platform_guard_and_safe_pid_parsing(self):
        with patch.object(focus.sys,"platform","win32"),patch.object(focus.subprocess,"run") as run:
            self.assertEqual(focus.foreground_pid(),0)
            self.assertFalse(focus.restore_previous_app(42))
            run.assert_not_called()
        with patch.object(focus,"run_script",return_value="42") as run:
            self.assertEqual(focus.foreground_pid(),42)
            self.assertFalse(focus.restore_previous_app("42"))
            self.assertFalse(focus.restore_previous_app(0))
            self.assertEqual(run.call_count,1)
        with patch.object(focus,"run_script",return_value="1") as run:
            self.assertTrue(focus.restore_previous_app(42))
            run.assert_called_once_with(focus._RESTORE,"42")

    def test_script_failure_is_nonfatal(self):
        with patch.object(focus.sys,"platform","darwin"),patch.object(focus.subprocess,"run",side_effect=OSError):
            self.assertEqual(focus.foreground_pid(),0)
            self.assertFalse(focus.restore_previous_app(42))

    def test_verified_source_and_idempotence(self):
        fixture=b"import sys\nfrom collections import namedtuple\nWindowSnapshot=namedtuple('WindowSnapshot','foreground handles')\n"
        sha=hashlib.sha1(b"blob "+str(len(fixture)).encode()+b"\0"+fixture).hexdigest()
        for ending in (b"\n",b"\r\n"):
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                target=root/"app"/"windowing.py"
                target.parent.mkdir()
                target.write_bytes(fixture.replace(b"\n",ending))
                with patch("bootstrap.MAC_WINDOWING_SHA",sha):
                    self.assertEqual(repair_mac_windowing(root),"applied")
                    self.assertTrue(target.read_bytes().endswith(MAC_WINDOWING_SUFFIX.replace(b"\n",ending)))
                    self.assertEqual(repair_mac_windowing(root),"already_fixed")
                    clean=target.read_bytes()
                    target.write_bytes((fixture+MAC_WINDOWING_SUFFIX_724).replace(b"\n",ending))
                    self.assertEqual(repair_mac_windowing(root),"applied")
                    self.assertEqual(target.read_bytes(),clean)
                    self.assertEqual(repair_mac_windowing(root),"already_fixed")
                    target.write_bytes((fixture+b"# user change\n"+MAC_WINDOWING_SUFFIX_724).replace(b"\n",ending))
                    self.assertEqual(repair_mac_windowing(root),"skipped_unrecognized_source")
                    target.write_bytes(clean+b"# user change"+ending)
                    self.assertEqual(repair_mac_windowing(root),"skipped_unrecognized_source")
