"""Experimental passive video-channel DM observer in the managed browser.

One retained account-owned page, only after a successful guarded collection.
No injected timers, refreshes, new platform endpoints or credentials.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from . import shipinhao_dm as dm

LOG=logging.getLogger("mediahub.channels.live")
_live=None
ENDPOINTS={"get-new-msg","get-session-info","get-finder-username"}


def enabled():
    path=os.environ.get("MEDIAHUB_NOTIFICATION_DB")
    if not path:
        return False
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=0.5)) as db:
            row=db.execute("""SELECT p.enabled,c.enabled FROM inbox_poll_config p
                JOIN inbox_channels_config c ON p.id=c.id WHERE p.id=1""").fetchone()
            return row==(1,1)
    except (OSError,ValueError,sqlite3.Error):
        return False


def endpoint(url):
    try:
        p=urlsplit(url)
    except ValueError:
        return None
    if p.scheme!="https" or p.netloc!="channels.weixin.qq.com" or not p.path.startswith(dm.PREFIX):
        return None
    name=p.path[len(dm.PREFIX):]
    return name if name in ENDPOINTS else None


def verified_threads(data,self_uid,profiles):
    # Only native new-message rows scoped to the verified self UID and a real
    # server message ID. Do not infer a sender from a nickname or unread count.
    rows=data.get("msg")
    if not isinstance(rows,list) or not self_uid:
        return []
    accepted=[]
    for row in rows[:dm.MAX_ROWS]:
        if not isinstance(row,dict):
            continue
        sender=dm.identifier(row.get("fromUsername") or row.get("fromUserName"))
        receiver=dm.identifier(row.get("toUsername") or row.get("toUserName"))
        if (sender and sender!=self_uid and receiver==self_uid
                and dm.identifier(row.get("svrMsgId") or row.get("msgId"))):
            accepted.append(row)
    return dm.normalize(accepted,profiles,self_uid)


def account_allowed(identity):
    # All platform admission remains in CreatorHub; do not hold a resident
    # page across a hard risk denial or an invalid/deleted account.
    try:
        from app.db import get_session
        from app.models import DouyinAccount
        from app import runtime
        from app.risk import OperationKind
        with get_session() as db:
            account=db.get(DouyinAccount,identity.account_id)
            if account is None or account.platform!="shipinhao" or account.status!="active":
                return False
        return runtime.engine is not None and runtime.engine.risk.preflight(
            identity.account_id,OperationKind.READ_LIGHT).allowed
    except Exception:
        return False


class Observer:
    def __init__(self,mgr,identity,page,self_uid,profiles):
        self.mgr=mgr
        self.identity=identity
        self.page=page
        self.self_uid=self_uid
        self.profiles=dict(profiles)
        self.stop=asyncio.Event()
        self.pending=None
        self.task=None

    def on_response(self,response):
        if self.stop.is_set() or self.page.is_closed():
            return
        name=endpoint(response.url)
        if name is None:
            return
        try:
            if response.request.method!="POST" or response.request.frame!=self.page.main_frame:
                return
        except Exception:
            return
        # A native auth/rate-limit failure closes the resident page, leaving
        # the existing guarded scheduled fallback to decide when to retry.
        if response.status not in (200,201):
            if response.status in (401,403,429):
                self.stop.set()
            return
        if self.pending is None or self.pending.done():
            self.pending=asyncio.create_task(self.consume(name,response))

    async def consume(self,name,response):
        try:
            if self.stop.is_set() or not enabled() or not account_allowed(self.identity):
                self.stop.set()
                return
            raw=await asyncio.wait_for(response.body(),timeout=5)
            if len(raw)>dm.MAX_BYTES:
                return
            data=dm.unwrap(json.loads(raw))
            if self.stop.is_set() or not enabled() or self.page.is_closed():
                return
            if name=="get-finder-username":
                observed=dm.identifier(data.get("finderUsername") or data.get("username") or data.get("finder_username") or data.get("finderUserName"))
                if observed!=self.self_uid:
                    self.stop.set()
            elif name=="get-session-info":
                values=data.get("sessionInfo")
                if isinstance(values,list):
                    for row in values[:dm.MAX_THREADS]:
                        if isinstance(row,dict):
                            ident=dm.identifier(row.get("sessionId"))
                            if ident:
                                self.profiles[ident]=row
                    # Bounded in-memory identity cache; no customer body storage.
                    while len(self.profiles)>100:
                        self.profiles.pop(next(iter(self.profiles)))
            elif name=="get-new-msg":
                threads=verified_threads(data,self.self_uid,self.profiles)
                if threads:
                    dm.persist(self.identity.account_id,threads)
                    LOG.info("video-channel native DM response persisted")
        except dm.ReadError:
            self.stop.set()
        except (ValueError,TypeError,TimeoutError):
            pass
        except Exception:
            LOG.warning("video-channel native DM observer read failed")

    async def run(self):
        global _live
        try:
            while not self.stop.is_set() and not self.page.is_closed():
                if (self.page.url.split("?",1)[0].rstrip("/")!=dm.PAGE
                        or not enabled() or not account_allowed(self.identity)):
                    break
                try:
                    await asyncio.wait_for(self.stop.wait(),timeout=5)
                except TimeoutError:
                    pass
        finally:
            self.stop.set()
            try:
                self.page.remove_listener("response",self.on_response)
            except Exception:
                pass
            if self.pending is not None:
                self.pending.cancel()
                await asyncio.gather(self.pending,return_exceptions=True)
            try:
                # Only release the page created by the existing guarded read;
                # never close a user-opened tab or arbitrary account context.
                if not self.page.is_closed():
                    async with self.mgr.lock_for(self.identity.account_id):
                        await asyncio.wait_for(self.mgr.finish_page(self.identity,self.page),timeout=8)
            except Exception:
                try:
                    await asyncio.wait_for(self.page.close(),timeout=3)
                except Exception:
                    pass
            if _live is self:
                _live=None
            LOG.info("video-channel native DM observer stopped")


def retain(mgr,identity,page,self_uid,profiles):
    global _live
    # Called only after a successful, guarded collection. One resident page
    # per process; do not replace or evict a live account to gain another slot.
    if (_live is not None or not enabled() or not self_uid
            or type(getattr(identity,"account_id",None)) is not int
            or getattr(identity,"platform","")!="shipinhao"):
        return False
    observer=Observer(mgr,identity,page,self_uid,profiles)
    try:
        page.on("response",observer.on_response)
        observer.task=asyncio.create_task(observer.run())
    except Exception:
        try:
            page.remove_listener("response",observer.on_response)
        except Exception:
            pass
        return False
    _live=observer
    LOG.info("video-channel native DM observer started")
    return True
