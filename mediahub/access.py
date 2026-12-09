"""Optional authenticated TLS access to the analytics service only."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hmac
import ipaddress
import os
from pathlib import Path
import ssl


@dataclass(frozen=True)
class Access:
    host: str = "127.0.0.1"
    cert: str = ""
    key: str = ""
    password: str = ""
    native_lan: bool = False

    @classmethod
    def from_env(cls):
        host = os.getenv("MEDIAHUB_LAN_HOST", "").strip()
        if not host:
            return cls()
        ip = ipaddress.IPv4Address(host)
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or not ip.is_private:
            raise ValueError("LAN requires a specific private IPv4 address")
        cert = os.getenv("MEDIAHUB_LAN_CERT", "")
        key = os.getenv("MEDIAHUB_LAN_KEY", "")
        password = os.getenv("MEDIAHUB_LAN_PASSWORD", "")
        if len(password) < 16 or not cert or not key:
            raise ValueError("LAN requires TLS certificate, key and password of at least 16 characters")
        if not Path(cert).is_file() or not Path(key).is_file():
            raise ValueError("LAN TLS files are missing")
        return cls(host,cert,key,password,os.getenv("MEDIAHUB_LAN_CREATORHUB","")=="1")

    @property
    def lan(self):
        return self.host != "127.0.0.1"

    def origin(self, port):
        return ("https" if self.lan else "http") + f"://{self.host}:{port}"

    def authenticated(self, header):
        if not self.lan:
            return True
        if not isinstance(header,str) or not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:],validate=True)
            expected = ("admin:"+self.password).encode("utf-8")
            return hmac.compare_digest(raw,expected)
        except (ValueError,UnicodeError):
            return False

    def wrap(self, server):
        if self.lan:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(self.cert,self.key)
            server.socket = ctx.wrap_socket(server.socket,server_side=True)
        return server
