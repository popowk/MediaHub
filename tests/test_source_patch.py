import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mediahub.source_patch import source_file, replace_source, blob_sha


class SourcePatchTest(unittest.TestCase):
    def test_compile_and_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            target=root/"app.py"
            raw=b"x=1\n"
            target.write_bytes(raw)
            self.assertEqual(source_file(root,"app.py"),target.resolve())
            self.assertEqual(blob_sha(b""),"e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")
            with self.assertRaises(SyntaxError):
                replace_source(target,raw,b"x=\n")
            self.assertEqual(target.read_bytes(),raw)
            self.assertEqual(replace_source(target,raw,b"x=2\n"),"applied")
            self.assertEqual(replace_source(target,raw,b"x=3\n"),"skipped_changed_source")
            self.assertEqual(target.read_bytes(),b"x=2\n")
            self.assertEqual(list(root.glob(".mediahub-patch-*")),[])
            self.assertIsNone(source_file(root,"missing.py"))
