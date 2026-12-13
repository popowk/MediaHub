"""One model configuration with a token-protected local OpenAI bridge.

CreatorHub persists only an ephemeral local bridge token, not the real provider
key. Its original channels and unrelated automation preferences are retained.
"""
from __future__ import annotations
import hmac
import json
import secrets
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request,build_opener
from .ai import NoRedirect
from . import catalog
from .diagnostics import record,display,service_host

PREFIX="/_mediahub_ai/v1"
CHANNEL_NAME="MediaHub 共享模型"
MAX_REQUEST=2*1024*1024
MAX_RESPONSE=16*1024*1024
AGENT_FIELDS=("tool_calling","output_token_parameter","timeout_seconds","max_rounds","max_output_tokens")
COPY_FIELDS=("enabled","source","channel_id","model_override","provider","base_url","api_path_mode","model",
             "output_token_parameter","temperature","max_output_tokens","timeout_seconds","max_chars","language_mode",
             "disable_thinking","proxy_mode","proxy_url","default_preset_id","custom_prompt","custom_presets")

class SharedAI:
    def __init__(self,wb):
        self.wb=wb
        self.token=secrets.token_hex(32)
        self.base_url=""
        self.lock=threading.Lock()
        self.state_lock=threading.Lock()
        self.revision=0
        self.next_check=0
        self.state={"status":"waiting","message":"配置 MediaHub 模型后自动同步"}
        self.channel_id=""
        self.signature=None
    def public(self):
        with self.state_lock:
            return dict(self.state)
    def invalidate(self):
        with self.state_lock:
            self.revision+=1
            self.next_check=0
            self.state={"status":"pending","message":"已保存模型，等待 CreatorHub 同步"}
    def configure(self,port):
        self.base_url=f"http://127.0.0.1:{port}"+PREFIX
    def tick(self,now=None):
        now=time.monotonic() if now is None else now
        # Never queue another probe or sync behind an active network operation.
        if not self.lock.acquire(blocking=False):
            return
        try:
            with self.state_lock:
                revision=self.revision
            cfg=self.wb.settings.get()
            with self.state_lock:
                if revision!=self.revision:
                    return
                if not cfg.enabled:
                    self.state={"status":"waiting","message":"尚未配置 MediaHub 模型；保留原 CreatorHub 配置"}
                    return
                if not self.base_url or now<self.next_check:
                    return
            if not self.wb.upstream_status.status(max_age=2)["ready"]:
                return
            with self.state_lock:
                if revision!=self.revision:
                    return
                self.next_check=now+60
            try:
                self.sync(cfg)
                state={"status":"ok","message":"CreatorHub 已使用 MediaHub 共享模型","model":cfg.model}
            except Exception as exc:
                d=record(self.wb.logger,exc,"CreatorHub","同步共享 AI 模型",stage="模型渠道与文案配置")
                state={"status":"error","message":display(d)}
            with self.state_lock:
                # Saving a model while network I/O is in progress must keep
                # the new revision pending, with no stale cooldown or status.
                if revision==self.revision:
                    self.state=state
        finally:
            self.lock.release()

    def sync(self,cfg):
        if len(cfg.model)>160:
            raise ValueError("shared model name too long")
        port=self.wb.upstream_port
        result=catalog.call(port,"/api/agent/channels",method="GET")
        channels=result["channels"]
        # Recognize only the dedicated channel using our local bridge prefix.
        shared=next((r for r in channels if r.get("id")==self.channel_id or (
            r.get("display_name")==CHANNEL_NAME and isinstance(r.get("base_url"),str)
            and r["base_url"].startswith("http://127.0.0.1:") and r["base_url"].endswith(PREFIX))),None)
        payload={k:shared[k] for k in AGENT_FIELDS if shared and k in shared}
        payload.update(display_name=CHANNEL_NAME,provider="openai_compatible",base_url=self.base_url,
                       api_key=self.token,api_path_mode="exact",model=cfg.model,
                       models=[{"id":cfg.model,"name":cfg.model}],enabled=True,mcp_enabled=False,
                       reasoning_mode="default")
        signature=(self.base_url,cfg.model,self.token)
        if shared is None or self.signature!=signature or not shared.get("api_key_set",True) or any(shared.get(k)!=payload[k] for k in ("provider","base_url","model","enabled","api_path_mode")):
            path="/api/agent/channels"+("/"+shared["id"] if shared else "")
            saved=catalog.call(port,path,payload,method="PUT" if shared else "POST")
            self.channel_id=saved["channel"]["id"]
            self.signature=signature
        else:
            self.channel_id=shared["id"]
        if result.get("active_channel_id")!=self.channel_id:
            catalog.call(port,f"/api/agent/channels/{self.channel_id}/activate",method="POST")
        settings=catalog.call(port,"/api/settings",method="GET")
        copy=settings.get("ai_config")
        if not isinstance(copy,dict):
            raise ValueError("shared AI upstream settings unavailable")
        if copy.get("source")!="channel" or copy.get("channel_id")!=self.channel_id or copy.get("model_override") or copy.get("proxy_mode") not in (None,"direct"):
            values={k:copy[k] for k in COPY_FIELDS if k in copy}
            values.update(source="channel",channel_id=self.channel_id,model_override="",proxy_mode="direct",proxy_url="")
            # Preserve prior enabled flag, custom prompt, presets and old secret.
            catalog.call(port,"/api/settings",{"ai_config":values},method="PUT")

def json_response(handler,status,body):
    raw=json.dumps(body,ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type","application/json; charset=utf-8")
    handler.send_header("Content-Length",str(len(raw)))
    handler.send_header("Cache-Control","no-store")
    handler.send_header("Connection","close")
    handler.end_headers()
    handler.wfile.write(raw)
    handler.close_connection=True

def fail(handler,status,message):
    json_response(handler,status,{"error":{"message":message,"type":"mediahub_shared_ai","code":status}})

def bridge_request(handler,shared):
    path=urlsplit(handler.path).path
    if not path.startswith(PREFIX+"/"):
        return False
    auth=handler.headers.get("Authorization","")
    # This route is not a browser endpoint. Never allow LAN or browser-origin
    # requests; require the per-process secret even on loopback.
    expected="Bearer "+shared.token
    if (handler.client_address[0]!="127.0.0.1" or handler.headers.get("Host")!=f"127.0.0.1:{handler.server.server_address[1]}"
            or handler.headers.get("Origin") or handler.headers.get("Sec-Fetch-Site")
            or not hmac.compare_digest(auth.encode("utf-8"),expected.encode("utf-8"))):
        fail(handler,403,"共享模型接口仅供本机 CreatorHub 使用")
        return True
    cfg=shared.wb.settings.get()
    if not cfg.enabled:
        fail(handler,503,"请先在 MediaHub 配置共享模型")
        return True
    if handler.command=="GET" and path==PREFIX+"/models":
        json_response(handler,200,{"object":"list","data":[{"id":cfg.model,"object":"model","owned_by":"MediaHub"}]})
        return True
    if handler.command!="POST" or path!=PREFIX+"/chat/completions":
        fail(handler,404,"不支持的共享模型接口")
        return True
    sent=False
    try:
        length=int(handler.headers.get("Content-Length","0"))
        if handler.headers.get("Transfer-Encoding") or not 0<length<=MAX_REQUEST:
            fail(handler,413,"共享模型请求长度无效")
            return True
        payload=json.loads(handler.rfile.read(length))
        if not isinstance(payload,dict) or not isinstance(payload.get("messages"),list):
            fail(handler,400,"共享模型请求格式无效")
            return True
        payload["model"]=cfg.model
        if cfg.reasoning_effort:
            payload["reasoning_effort"]=cfg.reasoning_effort
        endpoint=cfg.endpoint()
        target=urlsplit(endpoint)
        if target.hostname in ("127.0.0.1","localhost","::1") and target.port in (
                handler.server.server_address[1],shared.wb.upstream_port,getattr(shared,"public_port",None)):
            fail(handler,400,"模型地址不能指向 MediaHub 或 CreatorHub 本身")
            return True
        headers={"Content-Type":"application/json","Accept":"text/event-stream, application/json"}
        if cfg.api_key:
            headers["Authorization"]="Bearer "+cfg.api_key
        req=Request(endpoint,data=json.dumps(payload,ensure_ascii=False).encode("utf-8"),headers=headers,method="POST")
        with build_opener(NoRedirect()).open(req,timeout=90) as resp:
            content_type=resp.headers.get("Content-Type","application/json")
            if payload.get("stream"):
                if "text/event-stream" not in content_type.lower():
                    fail(handler,502,"模型未返回 SSE 流，请检查流式请求支持")
                    return True
                handler.send_response(200)
                handler.send_header("Content-Type","text/event-stream")
                handler.send_header("Cache-Control","no-cache, no-store")
                handler.send_header("Connection","close")
                handler.end_headers()
                sent=True
                handler.close_connection=True
                size=0
                while True:
                    chunk=resp.read1(16384)
                    if not chunk:
                        break
                    size+=len(chunk)
                    if size>MAX_RESPONSE:
                        break
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
            else:
                raw=resp.read(MAX_RESPONSE+1)
                if len(raw)>MAX_RESPONSE:
                    fail(handler,502,"共享模型响应超过限制")
                    return True
                result=json.loads(raw)
                json_response(handler,200,result)
    except (BrokenPipeError,ConnectionResetError):
        pass
    except Exception as exc:
        detail=record(shared.wb.logger,exc,"AI","共享模型请求",host=service_host(cfg.base_url),model=cfg.model)
        if not sent:
            status=exc.code if isinstance(exc,HTTPError) and 400<=exc.code<600 else 502
            fail(handler,status,detail["message"])
        else:
            handler.close_connection=True
    return True
