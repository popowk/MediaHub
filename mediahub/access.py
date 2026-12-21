"""Authenticated LAN access via HTTP sessions or legacy TLS credentials."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
import ssl


def private_ipv4(host):
    try:
        ip=ipaddress.IPv4Address(host)
    except (ValueError,TypeError):
        raise ValueError("LAN requires a specific private IPv4 address") from None
    if not any(ip in ipaddress.IPv4Network(n) for n in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")):
        raise ValueError("LAN requires a specific private IPv4 address")
    return str(ip)

@dataclass(frozen=True)
class Access:
    host: str = "127.0.0.1"
    cert: str = ""
    key: str = ""
    password: str = ""
    native_lan: bool = False
    password_verifier: str = field(default="",repr=False)
    username: str = "admin"
    session_login: bool = False
    _verified_header: bytes = field(default=b"",repr=False,compare=False,init=False)

    @classmethod
    def from_env(cls):
        host = os.getenv("MEDIAHUB_LAN_HOST", "").strip()
        if not host:
            return cls()
        host = private_ipv4(host)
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
        return ("https" if self.lan and self.cert and self.key else "http") + f"://{self.host}:{port}"

    def authenticated(self, header):
        if not self.lan:
            return True
        if not isinstance(header,str) or len(header)>1024 or not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:],validate=True)
            if self.password_verifier:
                # Cache only a digest of the last valid header, never the
                # password itself; static resources don't repeat PBKDF2 work.
                fingerprint=hashlib.sha256(raw).digest()
                if hmac.compare_digest(fingerprint,self._verified_header):
                    return True
                username,sep,password=raw.decode("utf-8").partition(":")
                from .network import check_password
                valid=username==self.username and bool(sep) and check_password(password,self.password_verifier)
                if valid:
                    object.__setattr__(self,"_verified_header",fingerprint)
                return valid
            expected = (self.username+":"+self.password).encode("utf-8")
            return hmac.compare_digest(raw,expected)
        except (ValueError,UnicodeError):
            return False

    def tls_context(self):
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version=ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.cert,self.key)
        return ctx

    def wrap(self, server):
        if self.lan and self.cert and self.key:
            server.socket = self.tls_context().wrap_socket(server.socket,server_side=True)
        return server
