import tempfile
import unittest
from pathlib import Path

from mediahub.source_patch import source_file, replace_source, blob_sha, transform_staged


class SourcePatchTest(unittest.TestCase):
    def test_compile_and_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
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


    def test_staged_patch_accepts_all_known_versions_and_preserves_crlf(self):
        raw=b"x=1\ny=1\n"
        stages=([("x=1","x=2")],[("x=2","x=3"),("y=1","y=2")],[("y=2","y=3")])
        versions=(raw,b"x=2\ny=1\n",b"x=3\ny=2\n",b"x=3\ny=3\n")
        for i,version in enumerate(versions):
            for newline in (b"\n",b"\r\n"):
                actual=version.replace(b"\n",newline)
                expected=(None,"already_fixed") if i==3 else (versions[-1].replace(b"\n",newline),"applied")
                self.assertEqual(transform_staged(actual,blob_sha(raw),stages),expected)
        for bad in (b"x=2\ny=2\n",b"x=3\ny=1\n",b"x=1\ny=3\n",raw+b"# local\n"):
            self.assertEqual(transform_staged(bad,blob_sha(raw),stages),(None,"skipped_unrecognized_source"))
        self.assertEqual(transform_staged(raw,blob_sha(raw),([("missing","new")],)),(None,"skipped_unrecognized_source"))
        with self.assertRaises(SyntaxError):
            transform_staged(raw,blob_sha(raw),([("x=1","x=")],))
