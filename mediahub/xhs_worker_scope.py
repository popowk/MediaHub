"""Inspect worker registrations and isolate only the temporary notification tab."""
from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from urllib.parse import urlsplit

HOME="https://www.xiaohongshu.com/notification"
UNKNOWN="service_worker_unknown"
UNVERIFIED="service_worker_scope_unknown"
COVERED="service_worker_scope_match"
CHANGED="service_worker_changed"


def _origin(u):
    if (not u.scheme or not u.hostname or u.username is not None or u.password is not None
            or not re.fullmatch(r"[a-z0-9.-]+",u.hostname,re.ASCII)):
        raise ValueError("invalid origin")
    port=u.port if u.port is not None else {"http":80,"https":443}.get(u.scheme)
    return u.scheme,u.hostname.rstrip("."),port


def live_workers(context,target=HOME):
    """Take a small identity snapshot, not a list of logged worker URLs."""
    try:
        workers=context.service_workers
        if not isinstance(workers,(list,tuple)) or len(workers)>128:
            return None
        origin=_origin(urlsplit(target))
        own=[]
        for worker in workers:
            url=urlsplit(worker.url)
            # Chromium also reports extension background workers. Only a
            # canonical extension origin is known to be unrelated to XHS.
            if url.scheme=="chrome-extension" and re.fullmatch(r"[a-p]{32}",url.netloc):
                continue
            who=_origin(url)
            if who==origin:
                own.append(worker)
            elif who[0]!="https" or who[2]!=443:
                return None
        return tuple(own)
    except Exception:
        return None


def scope_relation(scope,target=HOME):
    """SW registration scopes match URL prefixes, not script directories.

    Ignore the scope's query conservatively: notification pages can also have
    a query/trailing slash. Treat any such potentially covered variant as a
    match. Never infer a registration's effective scope from its script URL.
    """
    if not isinstance(scope,str) or not 1<=len(scope)<=4096:
        return "unknown"
    try:
        u=urlsplit(scope); dest=urlsplit(target)
        if _origin(u)!=_origin(dest):
            return "foreign"
        p=u.path or "/"
        if dest.path.startswith(p) or p.rstrip("/")==dest.path:
            return "covered"
        return "disjoint"
    except (TypeError,ValueError):
        return "unknown"


class WorkerScopeGuard:
    """One temporary tab/round. The first event inventories stored + live
    registrations in its partition; subsequent events update the guard. A
    new worker stops shared reads. Missing evidence or a lost session always
    stops this pass. No worker
    scope/script URL or registration ID is saved, logged or sent upstream.
    """
    def __init__(self,context,target=HOME):
        self.context=context
        self.target=target
        self.known=()
        self.reason=""
        self.disjoint=False
        self.session=None
        self.network_only=False

    async def isolate_blank_tab(self,page):
        """Keep the GET-only route in control even if a registration wakes up.
        CDP state belongs to this target/session, never the account context.
        """
        if (self.session is None or self.reason not in ("",COVERED)
                or page.url!="about:blank" or page.context is not self.context):
            return
        async def activate():
            await self.session.send("Network.enable")
            return await self.session.send("Network.setBypassServiceWorker",{"bypass":True})
        try:
            ack=await asyncio.wait_for(activate(),timeout=2)
        except Exception:
            return  # Retain ordinary scope checks, including a covered scope.
        if ack=={} and self.reason in ("",COVERED) and page.url=="about:blank":
            self.network_only=True
            self.reason=""

    def block(self):
        if self.reason:
            return self.reason
        live=live_workers(self.context,self.target)
        if live is None:
            return UNKNOWN
        if not self.network_only and any(not any(w is k for k in self.known) for w in live):
            return CHANGED
        return ""

    async def prepare(self,frame):
        live=live_workers(self.context,self.target)
        if live is None:
            self.reason=UNKNOWN
            return
        connect=getattr(self.context,"new_cdp_session",None)
        if not callable(connect):
            # A dormant registration is absent from service_workers. A
            # backend without registration introspection cannot prove safety.
            self.reason=UNVERIFIED
            return

        initial=asyncio.Event()
        def registrations(event):
            try:
                rows=event["registrations"]
                if not isinstance(rows,list) or len(rows)>256:
                    raise ValueError()
                for row in rows:
                    if type(row.get("isDeleted")) is not bool:
                        raise ValueError()
                    if row["isDeleted"]:
                        continue
                    value=scope_relation(row["scopeURL"],self.target)
                    if value=="unknown":
                        raise ValueError()
                    if value=="covered" and not self.network_only and not self.reason:
                        self.reason=COVERED
                    if value=="disjoint":
                        self.disjoint=True
            except (KeyError,ValueError,TypeError,AttributeError):
                self.reason=UNVERIFIED
            initial.set()
        def closed(*_):
            self.reason=UNVERIFIED

        async def inspect():
            self.session=await connect(frame)
            self.session.on("ServiceWorker.workerRegistrationUpdated",registrations)
            self.session.on("close",closed)
            # Observation only: no unregister, update/start/stop, network
            # interception, cookie access, new profile or worker dispatch.
            await self.session.send("ServiceWorker.enable")
            await initial.wait()
            if live and not self.reason:
                if not self.disjoint or len(live)>8:
                    self.reason=UNVERIFIED
                    return
                # A registration for one script isn't proof for every live
                # worker. Read only each current worker's own browser scope;
                # a stopped/replaced worker is uncertain, never allowlisted.
                scopes=await asyncio.gather(*(w.evaluate("() => self.registration.scope") for w in live))
                relations=[scope_relation(scope,self.target) for scope in scopes]
                if any(r not in ("covered","disjoint") for r in relations):
                    self.reason=UNVERIFIED
                elif "covered" in relations and not self.reason:
                    self.reason=COVERED
        try:
            await asyncio.wait_for(inspect(),timeout=2)
            self.known=live
        except Exception:
            self.reason=UNVERIFIED

    async def close(self):
        if self.session is not None:
            with suppress(Exception):
                await asyncio.wait_for(self.session.detach(),timeout=1)
