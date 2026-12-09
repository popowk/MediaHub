"""Local-only native CreatorHub view on the same public HTTP listener.

Distinct local host names keep the original API paths separate without
rewriting upstream source or weakening its same-origin checks.
"""
from __future__ import annotations
import http.client
from urllib.parse import urlsplit,urlunsplit

MAX_BODY=128*1024*1024

def native_request(handler,wb,access):
    port=handler.server.server_address[1]
    if access.lan or handler.headers.get("Host")!=f"localhost:{port}":
        return False
    if handler.client_address[0]!="127.0.0.1":
        handler.response({"error":"local access only"},403)
        return True
    origin=f"http://localhost:{port}"
    path=handler.path
    parts=urlsplit(path)
    if (parts.scheme or parts.netloc or not path.startswith("/") or path.startswith("//")
            or len(path)>8192 or parts.path.startswith("/_mediahub_ai/")):
        handler.response({"error":"invalid native route"},400)
        return True
    write=handler.command not in ("GET","HEAD")
    supplied=handler.headers.get("Origin")
    if ((write and supplied!=origin) or (supplied and supplied!=origin)
            or (parts.path.startswith("/api/") and handler.headers.get("Sec-Fetch-Site") in ("cross-site","same-site"))):
        handler.response({"error":"invalid origin"},403)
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
    if not wb.upstream_status.status()["ready"]:
        handler.response({"error":"CreatorHub 后台尚未就绪，请返回 MediaHub 查看状态"},503)
        return True
    target=f"127.0.0.1:{wb.upstream_port}"
    connection=http.client.HTTPConnection("127.0.0.1",wb.upstream_port,timeout=120)
    sent=False
    try:
        # Never forward browser cookies, credentials, arbitrary Host or Origin.
        headers={k:handler.headers[k] for k in ("Accept","Content-Type","Range","If-None-Match","If-Modified-Since","Last-Event-ID") if handler.headers.get(k)}
        headers["Host"]=target
        if supplied:
            headers["Origin"]="http://"+target
        body=None
        if length:
            body=handler.rfile.read(length)
            if len(body)!=length:
                raise OSError("incomplete body")
            headers["Content-Length"]=str(length)
        connection.request(handler.command,path,body=body,headers=headers)
        response=connection.getresponse()
        handler.send_response(response.status)
        for key,value in response.getheaders():
            low=key.lower()
            if low in ("content-type","content-length","content-disposition","content-range","accept-ranges","etag","last-modified","content-encoding"):
                handler.send_header(key,value)
            elif low=="location":
                redirect=urlsplit(value)
                if redirect.netloc==target and redirect.scheme=="http":
                    value=urlunsplit(("http",f"localhost:{port}",redirect.path,redirect.query,redirect.fragment))
                elif redirect.scheme or redirect.netloc:
                    continue
                handler.send_header(key,value)
        handler.send_header("Cache-Control","no-store")
        handler.send_header("X-Content-Type-Options","nosniff")
        handler.send_header("X-Frame-Options","DENY")
        handler.send_header("Referrer-Policy","no-referrer")
        handler.send_header("Connection","close")
        handler.end_headers()
        sent=True
        handler.close_connection=True
        if handler.command!="HEAD":
            while True:
                chunk=response.read1(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
    except (OSError,http.client.HTTPException):
        if not sent:
            handler.response({"error":"CreatorHub 页面连接失败，请返回 MediaHub 查看后台状态"},502)
        handler.close_connection=True
    finally:
        connection.close()
    return True
