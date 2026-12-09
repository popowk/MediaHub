import hashlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from mediahub.backup import backup, list_backups
from mediahub.updates import release, stage, inspect_archive, transfer_url, DOWNLOAD, ASSET


def archive(files):
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z:
        for name,content in files.items():
            z.writestr(name,content)
    return buf.getvalue()


class MaintenanceTest(unittest.TestCase):
    def test_sqlite_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            db=sqlite3.connect(root/"metrics.sqlite")
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE test (value TEXT)")
                db.execute("INSERT INTO test VALUES ('saved')")
                db.commit()
                (root/"model.json").write_text("not copied")
                info=backup(root)
                self.assertEqual(len(info["files"]),1)
                self.assertEqual(list_backups(root)[0]["id"],info["id"])
                dest=root/"backups"/info["id"]/"metrics.sqlite"
                copied=sqlite3.connect(dest)
                try:
                    self.assertEqual(copied.execute("SELECT value FROM test").fetchone()[0],"saved")
                finally:
                    copied.close()
                self.assertFalse((dest.parent/"model.json").exists())
            finally:
                db.close()

    def test_release_verification_and_staging(self):
        data=archive({"bootstrap.py":"print('test')","mediahub/__init__.py":""})
        tag="v0.2.0"
        url=DOWNLOAD+tag+"/"+ASSET
        item={"tag_name":tag,"draft":False,"prerelease":False,
              "assets":[{"name":ASSET,"size":len(data),"digest":"sha256:"+hashlib.sha256(data).hexdigest(),
                         "browser_download_url":url}]}
        class Response(io.BytesIO):
            def geturl(self):
                return url
        with tempfile.TemporaryDirectory() as tmp, patch("mediahub.updates.get_json",return_value=[item]):
            self.assertTrue(release()["available"])
            self.assertFalse(release("dev")["available"])
            with patch("mediahub.updates.urlopen",return_value=Response(data)):
                result=stage(Path(tmp))
            self.assertTrue(result["staged"])
            self.assertEqual((Path(tmp)/"updates"/result["filename"]).read_bytes(),data)
            with patch("mediahub.updates.urlopen",return_value=Response(b"x"*len(data))):
                with self.assertRaises(ValueError):
                    stage(Path(tmp))
            self.assertEqual(len(list((Path(tmp)/"updates").glob("*.partial"))),0)

    def test_unsafe_archives_and_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"archive.zip"
            for name in ("../outside","data/private.sqlite","/absolute","C:/bad"):
                path.write_bytes(archive({"bootstrap.py":"","mediahub/__init__.py":"",name:"bad"}))
                with self.assertRaises(ValueError):
                    inspect_archive(path)
        self.assertEqual(transfer_url("https://github.com/example","https://mirror.example"),
                         "https://mirror.example/https://github.com/example")
        with self.assertRaises(ValueError):
            transfer_url("https://github.com/example","http://mirror.example")
