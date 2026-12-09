"""Bounded cookie sessions for trusted HTTP LANs. Never a replacement for TLS."""
from __future__ import annotations
import hashlib
import hmac
from http.cookies import SimpleCookie,CookieError
import secrets
import threading
import time
from .network import check_password

COOKIE="mediahub_session"
LIFETIME=12*3600

class Sessions:
    def __init__(self,access):
        self.access=access
        self.lock=threading.Lock()
        self.tokens={}
        self.attempts={}
    def digest(self,token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()
    def cookie_token(self,header):
        try:
            if not isinstance(header,str) or len(header)>4096:
                return ""
            jar=SimpleCookie()
            jar.load(header)
            token=jar[COOKIE].value if COOKIE in jar else ""
            return token if len(token)==64 and all(c in "0123456789abcdef" for c in token) else ""
        except (CookieError,ValueError):
            return ""
    def valid(self,header):
        token=self.cookie_token(header)
        if not token:
            return False
        key=self.digest(token)
        with self.lock:
            expiry=self.tokens.get(key,0)
            if expiry<=time.monotonic():
                self.tokens.pop(key,None)
                return False
            return True
    def login(self,ip,username,password):
        with self.lock:
            now=time.monotonic()
            self.attempts={k:v for k,v in self.attempts.items() if now-v[0]<60}
            key=str(ip)
            count=self.attempts.get(key,(now,0))[1]
            if count>=5 or sum(v[1] for v in self.attempts.values())>=30:
                return None,429
            self.attempts[key]=(now,count+1)
            if not isinstance(username,str) or not isinstance(password,str) or len(password)>128 or len(username)>64:
                return None,401
            ok=check_password(password,self.access.password_verifier)
            if not ok or not hmac.compare_digest(username.encode("utf-8"),self.access.username.encode("utf-8")):
                return None,401
            self.tokens={k:v for k,v in self.tokens.items() if v>now}
            if len(self.tokens)>=64:
                self.tokens.pop(min(self.tokens,key=self.tokens.get))
            token=secrets.token_hex(32)
            self.tokens[self.digest(token)]=now+LIFETIME
            self.attempts.pop(key,None)
            return token,200
    def logout(self,header):
        token=self.cookie_token(header)
        if token:
            with self.lock:
                self.tokens.pop(self.digest(token),None)
    def header(self,token):
        return f"{COOKIE}={token or ''}; Path=/; HttpOnly; SameSite=Strict; Max-Age={LIFETIME if token else 0}"
