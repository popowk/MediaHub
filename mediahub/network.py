"""Persistent, opt-in network access. A failed LAN listener never removes loopback."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import threading

from .access import Access, private_ipv4
from .diagnostics import record,display
from .maintenance_handoff import atomic

ITERATIONS=600_000


def username_value(value):
    if not isinstance(value,str) or not 1<=len(value)<=64 or any(not c.isprintable() or c.isspace() or c==":" for c in value):
        raise ValueError("invalid LAN username")
    return value


def detect_host():
    # UDP connect only selects a local route; no packet is sent.
    candidates=[]
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as probe:
            probe.connect(("1.1.1.1",53))
            candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        candidates.extend(x[4][0] for x in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET,socket.SOCK_STREAM))
    except OSError:
        pass
    for host in dict.fromkeys(candidates):
        try:
            return private_ipv4(host)
        except ValueError:
            continue
    raise ValueError("no private LAN address")

def verifier(password,salt=None):
    if not isinstance(password,str) or not 1<=len(password)<=128 or any(ord(c)<32 or ord(c)==127 for c in password):
        raise ValueError("invalid LAN password")
    salt=secrets.token_bytes(16) if salt is None else salt
    digest=hashlib.pbkdf2_hmac("sha256",password.encode("utf-8"),salt,ITERATIONS)
    return salt.hex()+":"+digest.hex()

def check_password(password,stored):
    try:
        if not isinstance(password,str) or len(password)>128:
            return False
        salt,digest=stored.split(":")
        if len(salt)!=32 or len(digest)!=64:
            return False
        return hmac.compare_digest(verifier(password,bytes.fromhex(salt)),stored)
    except (ValueError,TypeError,AttributeError):
        return False

class NetworkSettings:
    def __init__(self,directory):
        self.path=Path(directory)/"network.json"
        self.lock=threading.RLock()
        self.apply_listener=None
        self.active={"enabled":False,"url":"","native":False,"error":"","source":"disabled"}

    def read(self):
        if not self.path.exists():
            return None
        values=json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(values,dict) or type(values.get("enabled")) is not bool:
            raise ValueError("invalid LAN settings")
        return values

    def access(self):
        with self.lock:
            cfg=self.read()
            if cfg is None:
                return Access.from_env()
            if not cfg["enabled"]:
                return Access()
            host=(private_ipv4(cfg["host"]) if cfg.get("host") else detect_host()) if cfg.get("mode")=="http" else private_ipv4(cfg.get("host",""))
            if type(cfg.get("native")) is not bool:
                raise ValueError("invalid LAN settings")
            saved=cfg.get("verifier","")
            if not isinstance(saved,str) or len(saved)!=97:
                raise ValueError("invalid LAN password")
            http=cfg.get("mode")=="http"
            return Access(host=host,cert="" if http else cfg.get("cert",""),key="" if http else cfg.get("key",""),
                          native_lan=cfg["native"],password_verifier=saved,username="admin" if http else username_value(cfg.get("username","admin")),session_login=http)

    def public(self,port):
        with self.lock:
            try:
                cfg=self.read()
                if cfg is None:
                    legacy=Access.from_env()
                    cfg={"enabled":legacy.lan,"host":legacy.host if legacy.lan else "",
                         "username":legacy.username,"native":legacy.native_lan,"mode":"https" if legacy.lan else "http"}
                    has_password=bool(legacy.password)
                else:
                    has_password=bool(cfg.get("verifier"))
                public={"enabled":cfg["enabled"],"native":cfg.get("native",False),"mode":cfg.get("mode","https" if cfg["enabled"] else "http")}
                public["host"]=cfg.get("host","") if cfg.get("mode")=="http" else ""
                public["has_password"]=has_password
                public["config_error"]=""
            except (OSError,ValueError,TypeError):
                public={"enabled":False,"mode":"http","native":False,
                        "host":"","has_password":False,"config_error":"网络配置无效，请重新保存"}
            return {**public,"port":port,"live_apply":self.apply_listener is not None,"active":dict(self.active)}

    def save(self,payload,port):
        if not isinstance(payload,dict) or type(payload.get("enabled")) is not bool or type(payload.get("native")) is not bool:
            raise ValueError("invalid LAN settings")
        with self.lock:
            try:
                previous=self.read() or {}
            except (OSError,ValueError,TypeError):
                previous={}
            if not payload["enabled"]:
                # Preserve the last usable settings, but no LAN socket is opened
                # on the next start. This explicit file overrides legacy env.
                atomic(self.path,{**previous,"enabled":False,"native":False})
                return self.public(port)
            requested=payload.get("host",previous.get("host","") if previous.get("mode")=="http" else "")
            if not isinstance(requested,str):
                raise ValueError("无效局域网 IP")
            requested=requested.strip()
            host=private_ipv4(requested) if requested else detect_host()
            password=payload.get("password","")
            if not isinstance(password,str):
                raise ValueError("invalid LAN password")
            stored=verifier(password) if password else previous.get("verifier","")
            if not stored:
                # Environment passwords are not imported implicitly.
                raise ValueError("invalid LAN password")
            # Verify the selected address belongs to this computer, without
            # competing with an already active listener on the real port.
            try:
                with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as probe:
                    probe.bind((host,0))
            except OSError:
                raise ValueError("无法绑定 "+host+"，请确认该 IP 属于本机网卡") from None
            atomic(self.path,{"enabled":True,"mode":"http","host":requested,
                              "native":payload["native"],"verifier":stored})
            return self.public(port)

    def save_and_apply(self,payload,port):
        # Serialize saves, listener replacement and public state publication.
        # Invalid settings never interrupt the existing listener.
        with self.lock:
            self.save(payload,port)
            if self.apply_listener is not None:
                self.apply_listener()
            return self.public(port)


@contextmanager
def network_servers(workbench,port):
    from .web import create_server
    settings=workbench.network
    with create_server(workbench,port,Access()) as local:
        actual=local.server_address[1]
        secondary=None
        worker=None
        current=None

        def stop_secondary():
            nonlocal secondary,worker,current
            if secondary is not None:
                secondary.lan_retired=True
                secondary.shutdown()
                secondary.server_close()
                if worker is not None:
                    worker.join(timeout=5)
            secondary=worker=current=None

        def apply():
            nonlocal secondary,worker,current
            try:
                lan=settings.access()
                if secondary is not None and lan==current and worker.is_alive():
                    return
                # Never leave an old password or a disabled LAN listener active.
                stop_secondary()
                if not lan.lan:
                    settings.active={"enabled":False,"url":"","native":False,"error":"","source":"disabled"}
                    return
                secondary=create_server(workbench,actual,lan,configure_bridge=False)
                try:
                    worker=threading.Thread(target=secondary.serve_forever,daemon=True)
                    worker.start()
                except Exception:
                    secondary.server_close()
                    secondary=worker=None
                    raise
                current=lan
                settings.active={"enabled":True,"url":lan.origin(actual),"native":lan.native_lan,
                                 "error":"","source":"saved" if settings.path.exists() else "environment",
                                 "host":lan.host}
            except Exception as exc:
                # Fail closed on a changed or invalid configuration; loopback
                # stays available to correct the address or retry the bind.
                stop_secondary()
                detail=record(workbench.logger,exc,"网络访问","启动局域网监听",stage="局域网地址与端口绑定")
                settings.active={"enabled":False,"url":"","native":False,"error":display(detail),"source":"failed"}

        with settings.lock:
            settings.apply_listener=apply
            apply()
        try:
            yield local
        finally:
            with settings.lock:
                settings.apply_listener=None
                stop_secondary()
                settings.active={"enabled":False,"url":"","native":False,"error":"","source":"disabled"}
