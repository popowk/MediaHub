"""Bounded HTTP transport diagnostics, independent of request routing."""
from collections import OrderedDict, deque
import http.client
import json
import re
import threading
import time

from .native_gateway import safe_route


def diagnose(probes):
    """Summarize measured local transport only, not external platform health."""
    def state(name):
        row=probes.get(name)
        if not row:
            return "unknown"
        if row.get("error") or not 200<=row.get("status",0)<300:
            return "failed"
        if row.get("sample_limited"):
            return "limited"
        return "ok" if row.get("complete") is True else "failed"

    gateway,upstream=state("gateway_health"),state("upstream_health")
    gp,up=state("gateway_proxies"),state("upstream_proxies")
    if upstream=="failed":
        return {"code":"upstream_health","message":"CreatorHub 本地健康探测失败"}
    if gateway=="failed":
        return {"code":"gateway_health","message":"MediaHub 本地网关健康探测失败"}
    if up=="failed":
        return {"code":"upstream_read","message":"CreatorHub 本地代理列表读取异常"}
    if gp=="failed" and up=="ok":
        return {"code":"gateway_read","message":"本地网关转发探测异常，上游读取正常"}
    if all(s=="ok" for s in (gateway,upstream,gp,up)):
        return {"code":"local_ok","message":"本地探测正常，平台连接仍需单独确认"}
    return {"code":"unknown","message":"本地探测尚无完整结果"}


class TransportDiagnostics:
    def init_transport_diagnostics(self,logger,upstream_port):
        self._diagnostics_logger=logger
        self._diagnostics_upstream_port=upstream_port
        self._diagnostics_closed=False
        self.trace_lock=threading.Lock()
        self.traces=OrderedDict()
        self.browser_history=deque(maxlen=40)
        self.browser_count=0
        self.probe_result={}
        self.probe_running=False
        self.next_probe=0.0

    def close_transport_diagnostics(self):
        with self.trace_lock:
            self._diagnostics_closed=True

    def save_trace(self,handler,done):
        entry={"id":handler._trace_id,"route":handler.request_context(),
               "stage":handler._trace_stage,"status":handler._trace_status,
               "headers_started":handler._response_started,"finished":done,
               "elapsed_ms":round((time.monotonic()-handler._trace_started)*1000),
               "expected":handler._trace_expected,"upstream_bytes":handler._trace_upstream,
               "written_bytes":handler._trace_bytes,"error":handler._trace_error}
        with self.trace_lock:
            self.traces[handler._trace_id]=entry
            self.traces.move_to_end(handler._trace_id)
            while len(self.traces)>512:
                self.traces.popitem(last=False)
        return entry

    def finish_trace(self,handler):
        entry=self.save_trace(handler,True)
        if entry["stage"]=="stream_client_closed" and entry["status"]==200 and entry["headers_started"]:
            self._diagnostics_logger.info("SSE stream closed normally id=%s elapsed_ms=%d",entry["id"],entry["elapsed_ms"])
        elif entry["error"] or not entry["headers_started"]:
            self._diagnostics_logger.warning("HTTP trace %s",json.dumps(entry,ensure_ascii=False))

    def transport_summary(self):
        with self.trace_lock:
            return {"browser_events":self.browser_count,"recent":list(self.browser_history)[-20:],
                    "probe":dict(self.probe_result),"diagnosis":diagnose(self.probe_result),
                    "tracked":len(self.traces)}

    def browser_events(self,payload):
        failed=False
        events=[]
        with self.trace_lock:
            for item in payload:
                if not isinstance(item,dict):
                    continue
                ident=item.get("id","")
                kind=item.get("kind","")
                if not isinstance(ident,str) or not re.fullmatch(r"[a-f0-9]{24}",ident) or kind not in ("network_error","retry_ok","resource_error"):
                    continue
                elapsed=item.get("elapsed_ms",0)
                if type(elapsed) not in (int,float) or not 0<=elapsed<=600000:
                    elapsed=0
                route=item.get("route","")
                if not isinstance(route,str):
                    continue
                route=safe_route(route.split("?",1)[0][:240])
                entry={"id":ident,"kind":kind,"route":route,"elapsed_ms":round(elapsed),
                       "server":self.traces.get(ident)}
                if kind=="resource_error":
                    # No exact correlation is possible for image elements.
                    # Include only recent candidates, never claim a match.
                    entry["candidates"]=[v for v in reversed(self.traces.values())
                                         if v["route"]=="GET "+route][:3]
                self.browser_history.append(entry)
                self.browser_count+=1
                events.append(entry)
                failed=failed or kind!="retry_ok"
        for entry in events:
            self._diagnostics_logger.warning("Browser HTTP diagnostic %s",json.dumps(entry,ensure_ascii=False))
        if failed:
            self.schedule_probe()

    def schedule_probe(self):
        # Failure-triggered only, at most once a minute, no UI or data writes.
        with self.trace_lock:
            now=time.monotonic()
            if self._diagnostics_closed or self.probe_running or now<self.next_probe:
                return
            self.probe_running=True
            self.next_probe=now+60
        try:
            threading.Thread(target=self.probe_transport,daemon=True).start()
        except (RuntimeError,OSError):
            with self.trace_lock:
                self.probe_running=False

    def probe_transport(self):
        result={}
        try:
            for label,port,path in (
                ("gateway_health",self.server_address[1],"/health"),
                ("upstream_health",self._diagnostics_upstream_port,"/health"),
                ("gateway_proxies",self.server_address[1],"/creatorhub/api/proxies"),
                ("upstream_proxies",self._diagnostics_upstream_port,"/api/proxies")):
                with self.trace_lock:
                    if self._diagnostics_closed:
                        break
                start=time.monotonic()
                connection=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                response=None
                try:
                    connection.request("GET",path,headers={"Connection":"close"})
                    response=connection.getresponse()
                    expected=response.length
                    body=response.read(262145)
                    limited=len(body)>262144
                    result[label]={"status":response.status,"expected":expected,"read":len(body),
                                   "sample_limited":limited,
                                   "complete":not limited and (expected is None or expected==len(body))}
                except (OSError,http.client.HTTPException,ValueError) as exc:
                    result[label]={"error":type(exc).__name__}
                finally:
                    try:
                        if response is not None:
                            response.close()
                    finally:
                        connection.close()
                result[label]["elapsed_ms"]=round((time.monotonic()-start)*1000)
        finally:
            with self.trace_lock:
                self.probe_result=result
                self.probe_running=False
            self._diagnostics_logger.warning("Automatic HTTP probe %s",json.dumps(result,ensure_ascii=False))

