"""Same-origin CreatorHub subpath adapter for the pinned upstream frontend.

No upstream files are modified or redistributed. Only known root URL prefixes
are adapted on the fly; response streaming and binary resources stay intact.
"""
from __future__ import annotations
import http.client
import json
import re
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit,unquote

PREFIX="/creatorhub"
MAX_BODY=128*1024*1024
MAX_TEXT=16*1024*1024
ROOTS=("/api/","/static/","/guide/")
EXACT=("/api","/static","/guide","/health")
# Match a URL beginning at a string/HTML attribute/CSS url token, never the
# /api/ portion of an external URL. Preserve quoting and original source.
ROOT_LITERAL=re.compile(r"""(?P<lead>["'\x60]|url\(\s*)(?P<root>/(?:api|static|guide)(?=/|["'\x60)?#])|/health(?=["'\x60)?#]))""")
TEXT_MIMES={"text/html","text/css","text/javascript","application/javascript","application/x-javascript","application/json"}

def is_root_url(value):
    return isinstance(value,str) and (value.startswith(ROOTS) or value in EXACT or value.startswith(("/health?","/api?")))

def adapt_text(raw,mime):
    text=raw.decode("utf-8")
    if mime=="application/json":
        # API URLs sometimes arrive as fields rather than JS literals. Only
        # known root-relative URL values are prefixed; never rewrite arbitrary
        # substrings in user text, absolute URLs or numeric fields.
        def adapt(v):
            if isinstance(v,dict):
                return {k:adapt(x) for k,x in v.items()}
            if isinstance(v,list):
                return [adapt(x) for x in v]
            return PREFIX+v if is_root_url(v) else v
        return json.dumps(adapt(json.loads(text)),ensure_ascii=False,separators=(",",":")).encode("utf-8")
    return ROOT_LITERAL.sub(lambda m:m["lead"]+PREFIX+m["root"],text).encode("utf-8")

def embed_document(raw):
    # Style only the root HTML document. Do not alter source files, licenses,
    # branding, upstream app state or API permissions.
    marker=b"</head>"
    if marker not in raw:
        return raw
    style=Path(__file__).with_name("native_embed.css").read_bytes()
    return raw.replace(marker,b'<style id="mediahub-embed-style">'+style+b'</style>'+marker,1)

def native_request(handler,wb,access):
    parts=urlsplit(handler.path)
    if not parts.path.startswith(PREFIX+"/"):
        return False
    # Use the public server's exact Host, credentials and Origin policy first.
    write=handler.command not in ("GET","HEAD")
    if not handler.allowed(write=write):
        return True
    if access.lan and not access.native_lan:
        handler.response({"error":"局域网 CreatorHub 原版管理未启用"},403)
        return True
    if handler.headers.get("Sec-Fetch-Site") in ("cross-site","same-site"):
        handler.response({"error":"invalid origin"},403)
        return True
    relative=parts.path[len(PREFIX):]
    decoded=unquote(relative)
    if (parts.scheme or parts.netloc or not relative.startswith("/")
            or len(handler.path)>8192 or "\\" in decoded or "//" in decoded
            or any(c in (".","..") for c in decoded.split("/"))
            or any(ord(c)<32 or ord(c)==127 for c in decoded)
            or not (relative=="/" or relative in EXACT or relative.startswith(ROOTS))):
        handler.response({"error":"invalid native route"},404)
        return True
    # The original tool remains an administrator console; even when opted into
    # LAN, operations that open a host-side browser/login window stay local.
    if access.lan and (relative.startswith(("/api/login/","/api/browser/","/api/browser-runtimes"))
                       or re.match(r"^/api/accounts/[^/]+/(?:relogin|browser)(?:/|$)",relative)):
        handler.response({"detail":"此操作需要在运行 MediaHub 的电脑上进行"},403)
        return True
    if handler.headers.get("Upgrade") or handler.headers.get("Transfer-Encoding"):
        handler.response({"error":"unsupported transport"},400)
        return True
    try:
        length=int(handler.headers.get("Content-Length","0"))
        if not 0<=length<=MAX_BODY:
            raise ValueError()
    except ValueError:
        handler.response({"error":"invalid body length"},413)
        return True
    if not wb.upstream_status.status(max_age=2)["ready"]:
        handler.response({"error":"CreatorHub 后台尚未就绪，请返回 MediaHub 查看状态"},503)
        return True
    target=f"127.0.0.1:{wb.upstream_port}"
    connection=http.client.HTTPConnection("127.0.0.1",wb.upstream_port,timeout=120)
    sent=False
    try:
        headers={k:handler.headers[k] for k in ("Accept","Content-Type","Range","Last-Event-ID") if handler.headers.get(k)}
        headers["Host"]=target
        headers["Accept-Encoding"]="identity"
        if handler.headers.get("Origin"):
            headers["Origin"]="http://"+target
        body=None
        if length:
            body=handler.rfile.read(length)
            if len(body)!=length:
                raise OSError("incomplete body")
            headers["Content-Length"]=str(length)
        path=urlunsplit(("","",relative,parts.query,""))
        connection.request(handler.command,path,body=body,headers=headers)
        response=connection.getresponse()
        mime=response.getheader("Content-Type","").split(";",1)[0].strip().lower()
        disposition=response.getheader("Content-Disposition","").lower()
        rewrite=(mime in TEXT_MIMES and response.status!=206
                 and not disposition.startswith("attachment") and handler.command!="HEAD")
        adapted=None
        if rewrite:
            raw=response.read(MAX_TEXT+1)
            if len(raw)>MAX_TEXT:
                raise ValueError("native text exceeds limit")
            if response.getheader("Content-Encoding","identity").lower() not in ("","identity"):
                raise ValueError("unexpected compressed native text")
            if raw:
                adapted=adapt_text(raw,mime)
                if mime=="text/html" and relative=="/":
                    adapted=embed_document(adapted)
            else:
                adapted=b""
        handler.send_response(response.status)
        for key,value in response.getheaders():
            low=key.lower()
            if low in ("content-type","content-disposition","content-range","accept-ranges","content-encoding"):
                if not rewrite or low not in ("content-range","accept-ranges","content-encoding"):
                    handler.send_header(key,value)
            elif low=="content-length" and not rewrite:
                handler.send_header(key,value)
            elif low=="location":
                redirect=urlsplit(value)
                if redirect.netloc==target and redirect.scheme=="http":
                    value=PREFIX+urlunsplit(("","",redirect.path,redirect.query,redirect.fragment))
                elif not redirect.scheme and not redirect.netloc and value.startswith("/") and not value.startswith("//"):
                    value=PREFIX+value
                elif redirect.scheme or redirect.netloc:
                    continue
                handler.send_header(key,value)
        if rewrite:
            handler.send_header("Content-Length",str(len(adapted)))
        handler.send_header("Cache-Control","no-store")
        handler.send_header("X-Content-Type-Options","nosniff")
        # Only our same-origin shell may frame the native page.
        handler.send_header("X-Frame-Options","SAMEORIGIN")
        handler.send_header("Content-Security-Policy","frame-ancestors 'self'; object-src 'none'")
        handler.send_header("Referrer-Policy","no-referrer")
        handler.send_header("Connection","close")
        handler.end_headers()
        sent=True
        handler.close_connection=True
        if handler.command!="HEAD":
            if rewrite:
                handler.wfile.write(adapted)
            else:
                while True:
                    chunk=response.read1(65536)
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
    except (OSError,http.client.HTTPException,ValueError,UnicodeError):
        if not sent:
            handler.response({"error":"CreatorHub 页面转发失败，请返回 MediaHub 查看后台状态"},502)
        handler.close_connection=True
    finally:
        connection.close()
    return True
