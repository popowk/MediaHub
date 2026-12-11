"""Local-only handoff from a managed web worker to its owning tray process."""
from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from .instance import instance_lock

TOKEN_ENV = "MEDIAHUB_SUPERVISOR_TOKEN"
UPDATE_NAME = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?-[0-9a-f]{12}\.zip")
BACKUP_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")

def validate(action, target):
    if not isinstance(target,str) or not (
        (action=="update" and UPDATE_NAME.fullmatch(target)) or
        (action=="restore" and BACKUP_ID.fullmatch(target))):
        raise ValueError("invalid maintenance target")

def atomic(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,mode="w",encoding="utf-8",delete=False) as f:
            tmp=Path(f.name)
            json.dump(value,f,ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

class Handoff:
    def __init__(self,directory):
        self.root=Path(directory)/"supervisor"
        self.request_path=self.root/"request.json"
        self.status_path=self.root/"status.json"

    def status(self):
        try:
            data=json.loads(self.status_path.read_text(encoding="utf-8"))
            return {k:data[k] for k in ("id","action","target","state","message","time") if k in data}
        except (OSError,ValueError,TypeError):
            return None

    def queue(self,token,action,target):
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{64}",token):
            raise ValueError("managed tray is required")
        validate(action,target)
        with instance_lock(self.root):
            if self.request_path.exists():
                raise ValueError("maintenance request already pending")
            request={"id":uuid.uuid4().hex,"action":action,"target":target,"token":token,"created":time.time()}
            atomic(self.request_path,request)
            self.write_status(request,"queued","已提交，托盘将停止服务后执行")
            return self.status()

    def take(self,token):
        with instance_lock(self.root):
            if not self.request_path.exists():
                return None
            try:
                request=json.loads(self.request_path.read_text(encoding="utf-8"))
                validate(request["action"],request["target"])
                if not isinstance(request["id"],str) or not re.fullmatch(r"[0-9a-f]{32}",request["id"]):
                    raise ValueError("invalid maintenance request")
                if not hmac.compare_digest(request["token"],token) or not 0<=time.time()-request["created"]<300:
                    self.write_status(request,"cancelled","维护请求过期或不属于当前服务")
                    return None
                self.write_status(request,"running","正在停止服务并执行维护")
                return request
            finally:
                self.request_path.unlink(missing_ok=True)

    def write_status(self,request,state,message):
        atomic(self.status_path,{"id":request.get("id"),"action":request.get("action"),
              "target":request.get("target"),"state":state,"message":message,"time":time.time()})
