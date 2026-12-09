import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request
from mediahub.access import Access
from mediahub.network import verifier
from mediahub.lan_session import Sessions
from mediahub.web import Workbench,create_server
from test_unified_gateway import FixtureHandler,running,OPENER
from http.server import ThreadingHTTPServer

class TestLan(Access):
    @property
    def lan(self):
        return True

class SessionTest(unittest.TestCase):
    def test_cookie_lifetime_and_limits(self):
        access=TestLan(username="operator",password_verifier=verifier("long-private-password!"),session_login=True)
        session=Sessions(access)
        for _ in range(5):
            self.assertEqual(session.login("192.168.1.2","operator","bad")[1],401)
        self.assertEqual(session.login("192.168.1.2","operator","long-private-password!")[1],429)
        token,status=session.login("192.168.1.3","operator","long-private-password!")
        self.assertEqual(status,200)
        self.assertTrue(session.valid(session.header(token)))
        self.assertNotIn(token,session.tokens)
        session.logout(session.header(token))
        self.assertFalse(session.valid(session.header(token)))

    def test_http_login_native_and_logout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            upstream=ThreadingHTTPServer(("127.0.0.1",0),FixtureHandler)
            upstream.received=[]
            with running(upstream):
                wb=Workbench(root/"upstream.db",root/"data"/"metrics.sqlite",upstream.server_address[1])
                access=TestLan(username="operator",password_verifier=verifier("long-private-password!"),
                               session_login=True,native_lan=True)
                try:
                    with running(create_server(wb,0,access)) as base:
                        def post(path,payload,headers=None):
                            return OPENER.open(Request(base+path,method="POST",data=json.dumps(payload).encode(),
                               headers={"Origin":base,"Content-Type":"application/json",**(headers or {})}),timeout=5)
                        with OPENER.open(base+"/",timeout=5) as response:
                            self.assertIn(b'id="login"',response.read())
                        for route in ("/api/status","/creatorhub/","/creatorhub/api/settings"):
                            with self.assertRaises(HTTPError) as e:
                                OPENER.open(base+route,timeout=5)
                            self.assertEqual(e.exception.code,401)
                            self.assertIsNone(e.exception.headers.get("WWW-Authenticate"))
                        payload={"username":"operator","password":"long-private-password!"}
                        with self.assertRaises(HTTPError) as e:
                            post("/api/session/login",payload,{"Origin":"http://evil.example"})
                        self.assertEqual(e.exception.code,403)
                        with post("/api/session/login",payload) as response:
                            header=response.headers["Set-Cookie"]
                            self.assertIn("HttpOnly",header)
                            self.assertIn("SameSite=Strict",header)
                            cookie=header.split(";",1)[0]
                        for route in ("/api/status","/creatorhub/","/creatorhub/api/settings"):
                            with OPENER.open(Request(base+route,headers={"Cookie":cookie}),timeout=5) as response:
                                self.assertEqual(response.status,200)
                        with self.assertRaises(HTTPError) as e:
                            OPENER.open(Request(base+"/api/network",headers={"Cookie":cookie}),timeout=5)
                        self.assertEqual(e.exception.code,403)
                        with post("/api/session/logout",{},{"Cookie":cookie}) as response:
                            self.assertIn("Max-Age=0",response.headers["Set-Cookie"])
                        with self.assertRaises(HTTPError) as e:
                            OPENER.open(Request(base+"/api/status",headers={"Cookie":cookie}),timeout=5)
                        self.assertEqual(e.exception.code,401)
                finally:
                    for h in list(wb.logger.handlers):
                        wb.logger.removeHandler(h)
                        h.close()
