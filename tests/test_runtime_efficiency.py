"""Regression tests for local runtime efficiency and interrupted transfers."""
import hashlib
import http.client
import io
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from mediahub.dm_queue import DMQueue
from mediahub.network import detect_host
from mediahub.notifications import Notifications
from mediahub.updates import ASSET, DOWNLOAD, stage
from test_maintenance import archive


class RuntimeEfficiencyTests(unittest.TestCase):
    def test_bindable_default_route_skips_hostname_lookup(self):
        with patch("mediahub.network.socket.socket") as sock,patch(
                "mediahub.network.verify_local_host") as verify,patch(
                "mediahub.network.socket.getaddrinfo") as dns:
            sock.return_value.__enter__.return_value.getsockname.return_value=("192.168.1.7",0)
            self.assertEqual(detect_host(),"192.168.1.7")
            verify.assert_called_once_with("192.168.1.7")
            dns.assert_not_called()

    def test_disconnected_default_route_uses_bindable_fallback(self):
        with patch("mediahub.network.socket.socket") as sock,patch(
                "mediahub.network.verify_local_host",side_effect=[ValueError("stale"),None]) as verify,patch(
                "mediahub.network.socket.getaddrinfo",return_value=[
                    (None,None,None,None,("192.168.2.9",0))]):
            sock.return_value.__enter__.return_value.getsockname.return_value=("192.168.1.7",0)
            self.assertEqual(detect_host(),"192.168.2.9")
            self.assertEqual(verify.call_count,2)

    def test_empty_unavailable_vault_routes_skip_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue=DMQueue(Path(tmp)/"queue.sqlite")
            notifications=Notifications()
            with patch.object(queue,"connect",side_effect=AssertionError("unneeded connection")):
                self.assertEqual(queue.drain_live(notifications),0)

    def test_scan_reads_all_route_cursors_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.sqlite"
            queue=DMQueue(Path(tmp)/"queue.sqlite")
            notifications=Notifications()
            now=int(time.time())
            for i in range(12):
                with patch("mediahub.notifications.time.time",return_value=now-60):
                    notifications.add(str(i),"https://open.feishu.cn/open-apis/bot/v2/hook/testabcd"+str(i),dm_enabled=True)
            with closing(sqlite3.connect(source)) as db,db:
                db.execute("CREATE TABLE dmmessage(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,conv_id TEXT,msg_id TEXT,create_time INTEGER,direction TEXT,text TEXT)")
                db.execute("INSERT INTO dmmessage VALUES(1,'xhs',1,'c','m',?,'in','body')",(now-10,))
            queries=[]
            original=queue.connect
            def traced():
                db=original()
                db.set_trace_callback(queries.append)
                return db
            with patch.object(queue,"connect",side_effect=traced):
                self.assertEqual(queue.scan(source,notifications),12)
                self.assertEqual(queue.scan(source,notifications),0)
            self.assertEqual(sum(q.startswith("SELECT route_id,last_id FROM dm_cursor") for q in queries),2)
            self.assertEqual(len(queue.list()),12)

    def test_incomplete_read_preserves_received_prefix_and_verifies_digest(self):
        data=archive({"bootstrap.py":"print('test')","mediahub/__init__.py":""})
        cut=len(data)//2
        tag="v0.2.0"
        url=DOWNLOAD+tag+"/"+ASSET
        info={"available":True,"tag":tag,"size":len(data),
              "digest":"sha256:"+hashlib.sha256(data).hexdigest(),"url":url}
        class Response(io.BytesIO):
            def geturl(self):
                return url
        class Interrupted(Response):
            def read(self,n=-1):
                raise http.client.IncompleteRead(data[:cut],len(data)-cut)
        response=Response(data[cut:])
        response.status=206
        response.headers={"Content-Range":f"bytes {cut}-{len(data)-1}/{len(data)}"}
        with tempfile.TemporaryDirectory() as tmp,patch("mediahub.updates.release",return_value=info),patch(
                "mediahub.updates.urlopen",side_effect=[Interrupted(data),response]) as get:
            result=stage(Path(tmp))
            self.assertEqual(get.call_args.args[0].get_header("Range"),f"bytes={cut}-")
            self.assertEqual((Path(tmp)/"updates"/result["filename"]).read_bytes(),data)
            self.assertFalse(list((Path(tmp)/"updates").glob("*.partial")))
