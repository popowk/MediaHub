import hashlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from mediahub.backup import backup, list_backups, BackupSchedule, restore
from mediahub.maintenance_handoff import Handoff
from mediahub.updates import release, stage, inspect_archive, transfer_url, DOWNLOAD, ASSET, UpdatePreferences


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
            with patch("mediahub.updates.urlopen") as download:
                cached=stage(Path(tmp))
                self.assertTrue(cached["reused"])
                self.assertEqual(cached["filename"],result["filename"])
                download.assert_not_called()
            (Path(tmp)/"updates"/result["filename"]).write_bytes(b"x"*len(data))
            with patch("mediahub.updates.urlopen",return_value=Response(b"x"*len(data))):
                with self.assertRaises(ValueError):
                    stage(Path(tmp))
            with patch("mediahub.updates.urlopen",return_value=Response(data)):
                self.assertTrue(stage(Path(tmp))["staged"])
            self.assertEqual((Path(tmp)/"updates"/result["filename"]).read_bytes(),data)
            self.assertEqual(len(list((Path(tmp)/"updates").glob("*.partial"))),0)

    def test_update_download_resumes_once_or_restarts_when_range_ignored(self):
        data=archive({"bootstrap.py":"print('test')","mediahub/__init__.py":""})
        tag="v0.2.0"
        url=DOWNLOAD+tag+"/"+ASSET
        info={"available":True,"tag":tag,"size":len(data),
              "digest":"sha256:"+hashlib.sha256(data).hexdigest(),"url":url}
        split=len(data)//2
        class Response(io.BytesIO):
            def __init__(self,body,status=200,content_range=None):
                super().__init__(body)
                self.status=status
                self.headers={"Content-Range":content_range}
            def geturl(self):
                return url
        class Interrupted(Response):
            def read(self,n=-1):
                if self.tell():
                    raise ConnectionResetError("interrupted")
                return super().read(split)
        for status in (200,206):
            with self.subTest(status=status),tempfile.TemporaryDirectory() as tmp,patch("mediahub.updates.release",return_value=info):
                second=Response(data[split:] if status==206 else data,status,
                    f"bytes {split}-{len(data)-1}/{len(data)}")
                with patch("mediahub.updates.urlopen",side_effect=[Interrupted(data),second]) as get:
                    result=stage(Path(tmp))
                    self.assertEqual(get.call_count,2)
                    self.assertEqual(get.call_args.args[0].get_header("Range"),f"bytes={split}-")
                self.assertEqual((Path(tmp)/"updates"/result["filename"]).read_bytes(),data)
                self.assertFalse(list((Path(tmp)/"updates").glob("*.partial")))
        with tempfile.TemporaryDirectory() as tmp,patch("mediahub.updates.release",return_value=info):
            with patch("mediahub.updates.urlopen",side_effect=[Interrupted(data),Response(data[split:],206,"bytes 0-1/2")]):
                with self.assertRaisesRegex(ValueError,"range response"):
                    stage(Path(tmp))
            self.assertFalse(list((Path(tmp)/"updates").iterdir()))

    def test_unsafe_archives_and_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"archive.zip"
            for name in ("../outside","data/private.sqlite","DATA/private.sqlite","/absolute","C:/bad","mediahub/CON.py","mediahub/foo. ","MediaHub/__init__.py","mediahub/__init__.py/child"):
                path.write_bytes(archive({"bootstrap.py":"","mediahub/__init__.py":"",name:"bad"}))
                with self.assertRaises(ValueError):
                    inspect_archive(path)
        self.assertEqual(transfer_url("https://github.com/example","https://mirror.example"),
                         "https://mirror.example/https://github.com/example")
        with self.assertRaises(ValueError):
            transfer_url("https://github.com/example","http://mirror.example")

    def test_restore_keeps_notification_delivery_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name in ("metrics.sqlite","reports.sqlite","notifications.sqlite"):
                db=sqlite3.connect(root/name)
                try:
                    db.execute("CREATE TABLE data (value TEXT)")
                    db.execute("INSERT INTO data VALUES ('before')")
                    db.commit()
                finally:
                    db.close()
            snapshot=backup(root)
            for name in ("metrics.sqlite","reports.sqlite","notifications.sqlite"):
                db=sqlite3.connect(root/name)
                try:
                    db.execute("UPDATE data SET value='after'")
                    db.commit()
                finally:
                    db.close()
            result=restore(root,snapshot["id"])
            self.assertEqual(result["restored"],["metrics.sqlite","reports.sqlite"])
            self.assertNotEqual(result["before_restore"],snapshot["id"])
            for name in ("metrics.sqlite","reports.sqlite","notifications.sqlite"):
                db=sqlite3.connect(root/name)
                try:
                    self.assertEqual(db.execute("SELECT value FROM data").fetchone()[0],
                                     "after" if name=="notifications.sqlite" else "before")
                finally:
                    db.close()
            (root/"backups"/snapshot["id"]/"metrics.sqlite").write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                restore(root,snapshot["id"])

    def test_daily_schedule_is_persistent_and_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            db=sqlite3.connect(root/"metrics.sqlite")
            db.close()
            schedule=BackupSchedule(root)
            self.assertIsNone(schedule.tick(now=100000))
            schedule.set_enabled(True)
            self.assertTrue(schedule.tick(now=100000)["automatic"])
            self.assertIsNone(BackupSchedule(root).tick(now=100001))
            self.assertTrue(BackupSchedule(root).tick(now=186400)["automatic"])
            self.assertEqual(len(list_backups(root)),2)

    def test_handoff_scope_and_single_consumption(self):
        with tempfile.TemporaryDirectory() as tmp:
            handoff=Handoff(Path(tmp))
            token="a"*64
            target="v0.1.0-dev.123456789abc-abcdef012345.zip"
            with self.assertRaises(ValueError):
                handoff.queue(token,"update","../unsafe.zip")
            with self.assertRaises(ValueError):
                handoff.queue("bad","update",target)
            result=handoff.queue(token,"update",target)
            self.assertEqual(result["state"],"queued")
            self.assertNotIn("token",result)
            with self.assertRaises(ValueError):
                handoff.queue(token,"update",target)
            self.assertIsNone(handoff.take("b"*64))
            self.assertEqual(handoff.status()["state"],"cancelled")
            handoff.queue(token,"update",target)
            request=handoff.take(token)
            self.assertEqual(request["target"],target)
            self.assertIsNone(handoff.take(token))
            self.assertEqual(handoff.status()["state"],"running")

    def test_update_preferences_follow_channel_and_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefs=UpdatePreferences(Path(tmp))
            with patch("mediahub.updates.current_version",return_value="0.1.129-dev"):
                self.assertEqual(prefs.read(),{"channel":"dev","proxy":""})
            prefs.save("stable","https://mirror.example/")
            self.assertEqual(UpdatePreferences(Path(tmp)).read(),{"channel":"stable","proxy":"https://mirror.example"})
            with self.assertRaises(ValueError):
                prefs.save("dev","https://example.com/?key=secret")
            self.assertEqual(prefs.read()["channel"],"stable")

    def test_numeric_dev_updates_never_downgrade(self):
        def item(tag):
            return {"tag_name":tag,"draft":False,"prerelease":True,
                    "assets":[{"name":ASSET,"size":100,"digest":"sha256:"+"a"*64,
                               "browser_download_url":DOWNLOAD+tag+"/"+ASSET}]}
        with patch("mediahub.updates.get_json",return_value=[item("v0.1.9-dev"),item("v0.1.129-dev"),item("v0.1.130-dev")]):
            with patch("mediahub.updates.current_version",return_value="0.1.129-dev"):
                self.assertEqual(release("dev")["tag"],"v0.1.130-dev")
            with patch("mediahub.updates.current_version",return_value="0.1.131-dev"):
                self.assertFalse(release("dev")["available"])
            with patch("mediahub.updates.current_version",return_value="0.1.130"):
                self.assertFalse(release("dev")["available"])

    def test_cleanup_keeps_latest_and_never_removes_unknown_files(self):
        from mediahub.backup import cleanup_backups
        import json
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            db=sqlite3.connect(root/"metrics.sqlite")
            db.execute("CREATE TABLE data (value TEXT)")
            db.execute("INSERT INTO data VALUES ('current')")
            db.commit()
            db.close()
            for n in range(1,6):
                ident=f"2026120{n}T000000Z-{'a'*8}"
                folder=root/"backups"/ident
                folder.mkdir(parents=True)
                (folder/"manifest.json").write_text(json.dumps({"id":ident,"files":[]}))
            unsafe=root/"backups"/"20261201T000000Z-aaaaaaaa"
            (unsafe/"user.txt").write_text("preserve")
            r=cleanup_backups(root)
            self.assertEqual(r["removed"],["20261202T000000Z-aaaaaaaa"])
            self.assertEqual(r["skipped"],["20261201T000000Z-aaaaaaaa"])
            self.assertEqual(r["remaining"],4)
            self.assertTrue((unsafe/"user.txt").exists())
            with self.assertRaises(ValueError):
                cleanup_backups(root,"20261205T000000Z-aaaaaaaa")
            with self.assertRaises(ValueError):
                cleanup_backups(root,"../metrics.sqlite")
            self.assertEqual(cleanup_backups(root,"20261203T000000Z-aaaaaaaa")["remaining"],3)
            db=sqlite3.connect(root/"metrics.sqlite")
            try:
                self.assertEqual(db.execute("SELECT value FROM data").fetchone()[0],"current")
            finally:
                db.close()
