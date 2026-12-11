"""Verify migration with a real local Git repository and synthetic source."""
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
import bootstrap

def git(root,*args):
    return subprocess.check_output(["git","-C",str(root),*args],text=True).strip()

class UpstreamMigrationTest(unittest.TestCase):
    def test_preserves_data_and_rejects_unknown_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            remote=root/"remote"
            remote.mkdir()
            git(remote,"init")
            git(remote,"config","user.name","test")
            git(remote,"config","user.email","test@example.invalid")
            relative="app/api/messages.py"
            target=remote/relative
            target.parent.mkdir(parents=True)
            old=b"async def outer():\n    source=None\n    effective_mode=None\n"+bootstrap.DM_SCOPE_OLD+b"        return source\n"
            target.write_bytes(old)
            (remote/".gitignore").write_text("data/\n")
            git(remote,"add",".")
            git(remote,"commit","-m","old")
            oldrev=git(remote,"rev-parse","HEAD")
            local=root/"local"
            subprocess.run(["git","clone",str(remote),str(local)],check=True)
            target.write_bytes(old+b"\n# new upstream\n")
            git(remote,"add",".")
            git(remote,"commit","-m","new")
            newrev=git(remote,"rev-parse","HEAD")
            localtarget=local/relative
            patched=old.replace(bootstrap.DM_SCOPE_OLD,bootstrap.DM_SCOPE_NEW)
            localtarget.write_bytes(patched+b"# unknown\n")
            data=local/"data"
            data.mkdir()
            db=data/"creatorhub.db"
            with closing(sqlite3.connect(db)) as con,con:
                con.execute("CREATE TABLE preserved (id INTEGER)")
                con.execute("INSERT INTO preserved VALUES (42)")
            with patch.multiple(bootstrap,PREVIOUS_REVISION=oldrev,REVISION=newrev,PREVIOUS_DM_SHA=bootstrap.blob_sha(old)):
                with self.assertRaisesRegex(RuntimeError,"未知修改"):
                    bootstrap.upgrade_source(local)
                self.assertEqual(localtarget.read_bytes(),patched+b"# unknown\n")
                localtarget.write_bytes(patched)
                bootstrap.upgrade_source(local)
                self.assertEqual(git(local,"rev-parse","HEAD"),newrev)
                self.assertEqual(localtarget.read_bytes().replace(b"\r\n",b"\n"),old+b"\n# new upstream\n")
                snapshot=root/"migration-backups"/(oldrev[:12]+"-before-"+newrev[:12]+".sqlite")
                for path in (db,snapshot):
                    with closing(sqlite3.connect(path)) as con:
                        self.assertEqual(con.execute("SELECT id FROM preserved").fetchone()[0],42)
