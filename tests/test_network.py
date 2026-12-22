import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
from urllib.error import HTTPError
from urllib.request import Request

from mediahub.access import Access,private_ipv4
from mediahub.network import NetworkSettings,check_password,network_servers
from mediahub.web import Workbench,create_server
from test_unified_gateway import running,OPENER

class NetworkTest(unittest.TestCase):
    def test_configuration_hash_and_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cert=root/"server.pem"
            key=root/"server.key"
            cert.touch()
            key.touch()
            settings=NetworkSettings(root)
            password="1"
            payload={"enabled":True,"native":True,"username":"operator","password":password}
            with patch("mediahub.network.detect_host",return_value="192.168.2.99"),patch("mediahub.network.socket.socket"):
                result=settings.save(payload,8001)
                stored=json.loads(settings.path.read_text(encoding="utf-8"))
                self.assertNotIn("password",stored)
                self.assertNotIn("username",stored)
                self.assertNotIn("username",result)
                self.assertNotIn("verifier",result)
                self.assertTrue(result["has_password"])
                self.assertFalse(result["active"]["enabled"])
                self.assertTrue(check_password(password,stored["verifier"]))
                self.assertFalse(check_password("wrong-password-123",stored["verifier"]))
                access=NetworkSettings(root).access()
                self.assertTrue(access.lan)
                self.assertTrue(access.native_lan)
                def auth(value):
                    return "Basic "+base64.b64encode(value.encode()).decode()
                self.assertTrue(access.authenticated(auth("admin:"+password)))
                self.assertTrue(access.authenticated(auth("admin:"+password)))
                self.assertFalse(access.authenticated(auth("other:"+password)))
                self.assertFalse(access.authenticated(auth("admin:wrong-password-123")))
                self.assertFalse(access.authenticated(None))
                self.assertFalse(access.authenticated("Basic garbage"))
                settings.save({**payload,"password":"","native":False},8001)
                self.assertEqual(settings.read()["verifier"],stored["verifier"])
                settings.save({"enabled":False,"native":False},8001)
                self.assertFalse(settings.access().lan)
                self.assertFalse(settings.public(8001)["enabled"])

    def test_validation_never_saves_invalid_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings=NetworkSettings(Path(tmp))
            for host in ("0.0.0.0","127.0.0.1","169.254.0.1","8.8.8.8","192.0.2.1","bad"):
                with self.assertRaises(ValueError):
                    private_ipv4(host)
            for host in ("10.0.0.4","172.16.0.1","192.168.1.5"):
                self.assertEqual(private_ipv4(host),host)
            with patch("mediahub.network.detect_host",return_value="192.168.1.5"), self.assertRaises(ValueError):
                settings.save({"enabled":True,"native":False,"password":""},8001)
            self.assertFalse(settings.path.exists())

    def test_network_authenticated_admin_and_failed_lan_preserves_loopback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            service=Workbench(root/"source.db",root/"data"/"metrics.sqlite",65534)
            try:
                with patch.object(service.network,"access",side_effect=OSError("bind failed")):
                    with network_servers(service,0) as server:
                        with running(server) as base:
                            with OPENER.open(base+"/health",timeout=5) as response:
                                self.assertEqual(json.load(response)["service"],"MediaHub")
                            with OPENER.open(base+"/api/network",timeout=5) as response:
                                config=json.load(response)
                            self.assertFalse(config["active"]["enabled"])
                            self.assertTrue(config["active"]["error"])
                            self.assertEqual(config["port"],server.server_address[1])
                            with patch("mediahub.web.local_interfaces",return_value=[{"host":"192.168.1.5","interface":"en0","default":True}]):
                                with OPENER.open(base+"/api/network/interfaces",timeout=5) as response:
                                    self.assertEqual(json.load(response)["interfaces"][0]["host"],"192.168.1.5")
                            with self.assertRaises(HTTPError) as err:
                                OPENER.open(Request(base+"/api/network",method="POST",data=b'{}',headers={"Origin":"https://evil.example","Content-Type":"application/json"}),timeout=5)
                            self.assertEqual(err.exception.code,403)
                            payload=json.dumps({"enabled":False,"native":False}).encode()
                            with OPENER.open(Request(base+"/api/network",method="POST",data=payload,headers={"Origin":base,"Content-Type":"application/json"}),timeout=5) as response:
                                self.assertFalse(json.load(response)["enabled"])
                class TestLan(Access):
                    @property
                    def lan(self):
                        return True
                    def origin(self,port):
                        return "http://127.0.0.1:"+str(port)
                    def wrap(self,server):
                        return server
                with running(create_server(service,0,TestLan(password="long-private-password!"))) as base:
                    auth="Basic "+base64.b64encode(b"admin:long-private-password!").decode()
                    with self.assertRaises(HTTPError) as err:
                        OPENER.open(base+"/api/network/interfaces",timeout=5)
                    self.assertEqual(err.exception.code,401)
                    for path in ("/api/network/interfaces","/api/network"):
                        # Windows interface discovery alone can spend five seconds
                        # in PowerShell before returning its safe fallback.
                        interfaces=path=="/api/network/interfaces"
                        with OPENER.open(Request(base+path,headers={"Authorization":auth}),timeout=15 if interfaces else 5) as r:
                            self.assertEqual(r.status,200)
                            if interfaces:
                                self.assertIsInstance(json.load(r)["interfaces"],list)
                    req=Request(base+"/api/network",method="POST",data=b'{"enabled":false,"native":false}',
                                headers={"Authorization":auth,"Origin":base,"Content-Type":"application/json"})
                    with OPENER.open(req,timeout=5) as r:
                        self.assertFalse(json.load(r)["enabled"])
            finally:
                for h in list(service.logger.handlers):
                    service.logger.removeHandler(h)
                    h.close()

    def test_second_listener_same_port_and_no_bridge_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            service=Workbench(root/"source.db",root/"data"/"metrics.sqlite",65534)
            actual_create=create_server
            secondary=Mock()
            access=Access(host="192.168.2.99",password="long-private-password!")
            def create(wb,port,access=None,**kwargs):
                if access.lan:
                    self.assertFalse(kwargs["configure_bridge"])
                    return secondary
                return actual_create(wb,port,access,**kwargs)
            try:
                with patch.object(service.network,"access",return_value=access),patch("mediahub.web.create_server",side_effect=create) as calls:
                    with network_servers(service,0) as server:
                        port=server.server_address[1]
                        self.assertEqual(calls.call_args_list[1].args[1],port)
                        self.assertEqual(service.network.active["url"],f"http://192.168.2.99:{port}")
                        self.assertTrue(service.network.active["enabled"])
                        self.assertIn(f":{port}/",service.shared_ai.base_url)
                    secondary.shutdown.assert_called_once()
                    secondary.server_close.assert_called_once()
            finally:
                for h in list(service.logger.handlers):
                    service.logger.removeHandler(h)
                    h.close()

    def test_explicit_interface_overrides_auto_and_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings=NetworkSettings(Path(tmp))
            with patch("mediahub.network.detect_host",return_value="192.168.2.99") as detect,patch("mediahub.network.socket.socket") as sock:
                payload={"enabled":True,"native":False,"host":"172.16.37.253","password":"1"}
                result=settings.save(payload,8001)
                self.assertEqual(result["host"],"172.16.37.253")
                sock.return_value.__enter__.return_value.bind.assert_called_once_with(("172.16.37.253",0))
                self.assertEqual(NetworkSettings(Path(tmp)).access().host,"172.16.37.253")
                detect.assert_not_called()
                previous=settings.path.read_bytes()
                sock.return_value.__enter__.return_value.bind.side_effect=OSError("not local")
                with self.assertRaisesRegex(ValueError,"无法绑定"):
                    settings.save({**payload,"host":"172.16.37.254"},8001)
                self.assertEqual(settings.path.read_bytes(),previous)
                sock.return_value.__enter__.return_value.bind.side_effect=None
                for host in ("0.0.0.0","127.0.0.1","8.8.8.8","invalid"):
                    with self.assertRaises(ValueError):
                        settings.save({**payload,"host":host},8001)
                settings.save({**payload,"host":"","password":""},8001)
                self.assertEqual(settings.access().host,"192.168.2.99")
                self.assertEqual(settings.public(8001)["host"],"")

    def test_live_apply_replaces_only_lan_listener_and_fails_closed(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            service=Workbench(root/"source.db",root/"data"/"metrics.sqlite",65534)
            created=[]
            reject=[False]
            address=["192.168.2.99"]
            def current_access():
                cfg=service.network.read() or {}
                if not cfg.get("enabled"):
                    return Access()
                return Access(host=cfg.get("host") or address[0],password_verifier=cfg["verifier"],
                              native_lan=cfg["native"],session_login=True)
            def create(wb,port,access=None,**kwargs):
                if not access.lan:
                    return create_server(wb,port,access,**kwargs)
                self.assertFalse(kwargs["configure_bridge"])
                if reject[0]:
                    raise OSError("port unavailable")
                stopped=threading.Event()
                listener=Mock()
                listener.serve_forever.side_effect=stopped.wait
                listener.shutdown.side_effect=stopped.set
                created.append((listener,port,access))
                return listener
            try:
                with patch.object(service.network,"access",side_effect=current_access),patch("mediahub.network.detect_host",return_value="192.168.2.99"),patch("mediahub.network.verify_local_host"),patch("mediahub.web.create_server",side_effect=create):
                    with network_servers(service,0) as server, running(server) as base:
                        def save(enabled,password="",native=False):
                            payload=json.dumps({"enabled":enabled,"native":native,"password":password}).encode()
                            with OPENER.open(Request(base+"/api/network",method="POST",data=payload,headers={"Origin":base,"Content-Type":"application/json"}),timeout=10) as response:
                                return json.load(response)
                        self.assertTrue(service.network.public(server.server_address[1])["live_apply"])
                        enabled=save(True,"1")
                        self.assertTrue(enabled["active"]["enabled"])
                        first,port,access=created[0]
                        self.assertEqual(port,server.server_address[1])
                        self.assertTrue(check_password("1",access.password_verifier))
                        self.assertTrue(save(True)["active"]["enabled"])
                        self.assertEqual(len(created),1)
                        changed=save(True,"2")
                        self.assertTrue(changed["active"]["enabled"])
                        self.assertEqual(len(created),2)
                        first.shutdown.assert_called_once()
                        first.server_close.assert_called_once()
                        self.assertTrue(first.lan_retired)
                        self.assertTrue(check_password("2",created[1][2].password_verifier))
                        reject[0]=True
                        failed=save(True,native=True)
                        self.assertFalse(failed["active"]["enabled"])
                        self.assertTrue(failed["active"]["error"])
                        created[1][0].shutdown.assert_called_once()
                        reject[0]=False
                        service.network.reconcile()
                        self.assertTrue(service.network.active["enabled"])
                        self.assertEqual(len(created),3)
                        service.network.reconcile()
                        self.assertEqual(len(created),3)
                        address[0]="172.16.37.253"
                        service.network.reconcile()
                        self.assertEqual(service.network.active["host"],address[0])
                        created[2][0].shutdown.assert_called_once()
                        self.assertEqual(len(created),4)
                        with patch("mediahub.network.verify_local_host",side_effect=ValueError("adapter disconnected")):
                            service.network.reconcile()
                            self.assertFalse(service.network.active["enabled"])
                            error=service.network.active["error"]
                            service.network.reconcile()
                            self.assertEqual(service.network.active["error"],error)
                        service.network.reconcile()
                        self.assertTrue(service.network.active["enabled"])
                        self.assertEqual(len(created),5)
                        self.assertFalse(save(False)["active"]["enabled"])
                        created[4][0].shutdown.assert_called_once()
                        service.network.reconcile()
                        self.assertEqual(len(created),5)
                        with OPENER.open(base+"/health",timeout=5) as response:
                            self.assertEqual(json.load(response)["service"],"MediaHub")
            finally:
                for h in list(service.logger.handlers):
                    service.logger.removeHandler(h)
                    h.close()

    def test_interface_discovery_filters_nonlocal_and_public_addresses(self):
        from mediahub.network import local_interfaces
        result=Mock(stdout="en0: flags=1\n    inet 172.16.37.253 netmask 0xffffff00\nen1: flags=1\n    inet 192.168.1.7 netmask 0xffffff00\nlo0: flags=1\n    inet 127.0.0.1 netmask 0xff000000\nen2: flags=1\n    inet 8.8.8.8 netmask 0xffffff00\n")
        def verify(host):
            if host=="192.168.1.7":
                raise ValueError("not bindable")
        with patch("mediahub.network.sys.platform","darwin"),patch("mediahub.network.subprocess.run",return_value=result),patch("mediahub.network.detect_host",return_value="172.16.37.253"),patch("mediahub.network.verify_local_host",side_effect=verify):
            self.assertEqual(local_interfaces(),[{"host":"172.16.37.253","interface":"en0","default":True}])

    def test_interface_discovery_fallback(self):
        from mediahub.network import local_interfaces
        with patch("mediahub.network.subprocess.run",side_effect=OSError("unavailable")),patch("mediahub.network.detect_host",return_value="192.168.1.5"),patch("mediahub.network.verify_local_host"):
            self.assertEqual(local_interfaces(),[{"host":"192.168.1.5","interface":"默认路由","default":True}])

    def test_named_adapter_follows_dhcp_without_switching_to_other_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings=NetworkSettings(Path(tmp))
            inventory=[{"interface":"en0","host":"192.168.1.5","default":True},
                       {"interface":"en1","host":"172.16.1.5","default":False}]
            with patch("mediahub.network.local_interfaces",side_effect=lambda:list(inventory)),patch("mediahub.network.verify_local_host"):
                settings.save({"enabled":True,"native":False,"interface":"en0","host":"192.168.1.5","password":"1"},8001)
                self.assertEqual(settings.public(8001)["interface"],"en0")
                self.assertEqual(settings.access().host,"192.168.1.5")
                inventory[0]={"interface":"en0","host":"192.168.1.9","default":False}
                self.assertEqual(NetworkSettings(Path(tmp)).access().host,"192.168.1.9")
                inventory.pop(0)
                with self.assertRaisesRegex(ValueError,"指定网卡"):
                    settings.access()
                inventory.append({"interface":"en0","host":"192.168.1.10","default":False})
                self.assertEqual(settings.access().host,"192.168.1.10")
                inventory.append({"interface":"en0","host":"192.168.1.11","default":False})
                with self.assertRaisesRegex(ValueError,"指定网卡"):
                    settings.access()
