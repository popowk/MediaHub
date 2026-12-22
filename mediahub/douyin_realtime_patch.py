"""Version-checked native Douyin receiver reliability repair."""
from .source_patch import source_file, replace_source, transform_staged

PATH = "app/engine/im_receiver.py"
SHA = "a06cbfb39ce2bf2f72d84b2f4205f4d8408c9625"
EDITS = [
  [
    "    async def _run(self, account_id: int):\n        from .. import runtime as app_runtime",
    "    async def _run(self, account_id: int):\n        try:\n            await self._run_douyin(account_id)\n        finally:\n            # SSE can remain open after the receiver exits (missing UID,\n            # guarded read deferral, credential failure, or transport exit).\n            state = self._accts.get(account_id)\n            if state and state.get(\"task\") is asyncio.current_task() and state[\"queues\"]:\n                self.publish(account_id, {\"type\": \"receiver_stopped\", \"account_id\": account_id})\n\n    async def _run_douyin(self, account_id: int):\n        from .. import runtime as app_runtime"
  ],
  [
    "        if m.get(\"msg_type\") in _SKIP_MSG_TYPES or not m.get(\"text\"):\n            return\n        conv_id = m.get(\"conv_id\") or \"\"",
    "        if m.get(\"msg_type\") in _SKIP_MSG_TYPES:\n            return\n        if not m.get(\"text\"):\n            from mediahub.douyin_realtime_patch import verified_empty_incoming\n            if platform != \"douyin\" or not verified_empty_incoming(m):\n                return\n            # Keep a truthful placeholder for a verified incoming message,\n            # not raw media payloads or guessed content.\n            m = {**m, \"text\": \"[非文本消息，正文请在平台查看]\"}\n        conv_id = m.get(\"conv_id\") or \"\""
  ],
  [
    "                    msg_id=mid or f\"ws:{ts}:{m.get('sender_uid')}\",\n                    direction=direction, msg_type=(\"video\" if card else \"text\"),",
    "                    msg_id=mid or f\"ws:{ts}:{m.get('sender_uid')}\",\n                    direction=direction, msg_type=(\"video\" if card else\n                        \"unknown\" if m.get(\"text\") == \"[非文本消息，正文请在平台查看]\" else \"text\"),"
  ]
]


def verified_empty_incoming(message):
    """Only real inbound single-chat notifications; no guessed message IDs."""
    kind=message.get("msg_type")
    sender=message.get("sender_uid")
    peer=message.get("peer_uid")
    mid=message.get("server_msg_id")
    conv=message.get("conv_id")
    ts=message.get("create_time")
    return (
        type(kind) is int and 0<kind<50000
        and message.get("is_self") is False
        and isinstance(sender,str) and bool(sender) and sender==peer
        and isinstance(conv,str) and bool(conv) and sender in conv.split(":")
        and isinstance(mid,str) and bool(mid.strip()) and not mid.startswith(("last:","ws:"))
        and type(ts) is int and ts>0
    )


WS_PATH="app/browser/douyin_im_ws.py"
WS_SHA="a38076ef109a831e8926e604808642164992f6cd"

WS_EDITS=(
    ('    strict_proxy: bool = False,\n) -> str:',
     '    strict_proxy: bool = False,\n    on_status: Optional[Callable[[str], None]] = None,\n) -> str:'),
    ('    failures = 0\n\n    def _stopping()',
     '    failures = 0\n\n    def notify_status(status):\n        if on_status is not None:\n            try:\n                on_status(status)\n            except Exception:\n                pass\n\n    def _stopping()'),
    ('                    last_ping = _t.monotonic()\n                    while not _stopping():',
     '                    notify_status("connected")\n                    last_ping = _t.monotonic()\n                    while not _stopping():'),
    ('            delay = min(60.0, 3.0 * (2 ** min(failures, 4)))',
     '            notify_status("reconnecting")\n            delay = min(60.0, 3.0 * (2 ** min(failures, 4)))'),
)

RECEIVER_STATUS_EDITS=(
    ('        try:\n            await receive_messages(\n                cookie, uid, on_msg, self_uid=uid,',
     '        def on_status(status):\n            if status in ("connected", "reconnecting"):\n                self.publish(account_id, {"type": "receiver_status", "account_id": account_id, "status": status})\n\n        try:\n            await receive_messages(\n                cookie, uid, on_msg, self_uid=uid,'),
    ('                proxy=proxy, user_agent=ua, strict_proxy=False,\n',
     '                proxy=proxy, user_agent=ua, strict_proxy=False, on_status=on_status,\n'),
    ('            _im_log.warning("实时私信入库失败(account=%s): %r", account_id, e)\n        # 推给 SSE 订阅者',
     '            _im_log.warning("实时私信入库失败(account=%s): %r", account_id, e)\n            return\n        # 推给 SSE 订阅者'),
)

def transform_ws(raw):
    return transform_staged(raw,WS_SHA,(WS_EDITS,),WS_PATH)

def repair_ws(source):
    target=source_file(source,WS_PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform_ws(raw)
    return replace_source(target,raw,changed) if status=="applied" else status

REPLAY_STATUS_EDITS=(
    ('        if is_active and platform == "douyin" and (not st["task"] or st["task"].done()):\n            st["task"] = asyncio.create_task(self._run(account_id))',
     '        if is_active and platform == "douyin" and (not st["task"] or st["task"].done()):\n            st.pop("native_status", None)\n            st["task"] = asyncio.create_task(self._run(account_id))\n        elif is_active and platform == "douyin" and st.get("native_status") in ("connected", "reconnecting"):\n            q.put_nowait({"type": "receiver_status", "account_id": account_id, "status": st["native_status"]})'),
    ('                self.publish(account_id, {"type": "receiver_stopped", "account_id": account_id})',
     '                state.pop("native_status", None)\n                self.publish(account_id, {"type": "receiver_stopped", "account_id": account_id})'),
    ('        def on_status(status):\n            if status in ("connected", "reconnecting"):\n                self.publish(account_id, {"type": "receiver_status", "account_id": account_id, "status": status})',
     '        def on_status(status):\n            state = self._accts.get(account_id)\n            if (state and state.get("task") is asyncio.current_task()\n                    and status in ("connected", "reconnecting")):\n                state["native_status"] = status\n                self.publish(account_id, {"type": "receiver_status", "account_id": account_id, "status": status})'),
)

CONTACT_EDITS=(
    ("        # 推给 SSE 订阅者\n        st = self._accts.get(account_id)",
     """        if platform == "douyin" and direction == "in":
            try:
                from mediahub.douyin_realtime_patch import schedule_contact
                schedule_contact(self, account_id, m)
            except Exception:
                pass
        # 推给 SSE 订阅者
        st = self._accts.get(account_id)"""),
)


def transform(raw, *, expected=None):
    # Keep migration validation for the older upstream revision intact.
    stages=(EDITS,RECEIVER_STATUS_EDITS,REPLAY_STATUS_EDITS,CONTACT_EDITS) if expected in (None,SHA) else (EDITS,)
    return transform_staged(raw,expected or SHA,stages,PATH)


def repair_douyin_realtime(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    if status!="applied":
        return status
    return replace_source(target,raw,changed)


def direct_peer(conv, uid):
    """Only a single Douyin private conversation containing the signed-in UID."""
    import re
    if not isinstance(conv,str) or not re.fullmatch(r"0:1:[1-9][0-9]{0,23}:[1-9][0-9]{0,23}",conv):
        return ""
    members=conv.split(":")[2:]
    return members[1-members.index(str(uid))] if members.count(str(uid))==1 else ""


def matching_profile(rows,conv,uid,peer):
    import json
    from .contact_details import clean_nickname
    if not peer or direct_peer(conv,uid)!=peer:
        return None
    matches=[r for r in rows if isinstance(r,dict) and r.get("conv_id")==conv]
    if len(matches)!=1 or matches[0].get("peer_uid")!=peer:
        return None
    row=matches[0]
    try:
        meta=json.loads(row.get("raw_json") or "{}")
    except (ValueError,TypeError):
        return None
    if not isinstance(meta,dict) or str(meta.get("self_uid"))!=str(uid):
        return None
    name=clean_nickname(row.get("peer_nickname"))
    return dict(row,peer_nickname=name) if name else None


def schedule_contact(receiver,account_id,message):
    """Start a bounded read after commit. Never wait inside the WS receiver."""
    import asyncio
    import time
    if not verified_empty_incoming(message) or abs(time.time()-message["create_time"])>120:
        return
    loop=asyncio.get_running_loop()
    state=receiver._accts.get(account_id)
    if not state or loop.time()<state.get("contact_due",0):
        return
    pending=state.setdefault("contact_pending",{})
    if len(pending)<20:
        pending[message["conv_id"]]=message["sender_uid"]
    if not state.get("contact_task"):
        async def run():
            try:
                await asyncio.sleep(.25)
                if receiver._accts.get(account_id) is state:
                    await _fill_contacts(receiver,account_id,state)
            except Exception:
                # Optional metadata must never disrupt receipt or delivery.
                pass
            finally:
                state.pop("contact_task",None)
                pending.clear()
        state["contact_task"]=loop.create_task(run())


async def _fill_contacts(receiver,account_id,state):
    import asyncio
    from datetime import datetime, timezone
    from app import runtime
    from app.db import get_session
    from app.models import DmConversation,DouyinAccount
    from app.platforms.douyin import DouyinClient,cookie_from_state
    from app.risk import OperationKind
    from app.transport_matrix import resolve_transport,douyin_client_environment
    from app.services import account_profiles
    from sqlmodel import select
    from .contact_details import clean_nickname

    def conversation(session,conv):
        return session.exec(select(DmConversation).where(
            DmConversation.platform=="douyin",DmConversation.account_id==account_id,
            DmConversation.conv_id==conv)).one_or_none()

    with get_session() as session:
        acc=session.get(DouyinAccount,account_id)
        if not acc or acc.platform!="douyin" or acc.status!="active" or not acc.uid:
            return
        uid,revision=str(acc.uid),acc.login_revision
        needed={}
        for conv,peer in state["contact_pending"].items():
            if direct_peer(conv,uid)!=peer:
                continue
            old=conversation(session,conv)
            if old and (clean_nickname(old.peer_nickname) or old.peer_uid not in ("",peer)):
                continue
            needed[conv]=peer
        if not needed or not runtime.engine:
            return
        if resolve_transport(runtime.cfg,"douyin","dm_sync",acc)["effective_mode"] not in ("api","hybrid"):
            return
        cookie=cookie_from_state(acc.storage_state or acc.creator_storage_state or "")
        if not cookie:
            return
        client=DouyinClient(cookie,account_profiles._direct_request_ua(acc),timeout=4,
                            proxy=acc.proxy or "",**douyin_client_environment(acc))

    async def read():
        async with client.session_scope():
            rows=await client.fetch_dm_conversations()
        return rows,client.last_error or ""

    # One coalesced API snapshot per account, without opening a browser,
    # fetching histories, deleting existing conversations or marking read.
    state["contact_due"]=asyncio.get_running_loop().time()+60
    rows,error=await asyncio.wait_for(runtime.engine.guarded_read_pair(
        account_id,OperationKind.READ_HEAVY,f"dm:{account_id}",read,empty_result=[]),7)
    if error or not rows or receiver._accts.get(account_id) is not state:
        return
    with get_session() as session:
        acc=session.get(DouyinAccount,account_id)
        if not acc or (acc.platform,acc.status,str(acc.uid),acc.login_revision)!=("douyin","active",uid,revision):
            return
        for conv,peer in needed.items():
            row=matching_profile(rows,conv,uid,peer)
            if not row:
                continue
            old=conversation(session,conv)
            if old is None:
                old=DmConversation(platform="douyin",account_id=account_id,fetched_at=datetime.now(timezone.utc).replace(tzinfo=None),**row)
            elif (old.peer_uid not in ("",peer) or clean_nickname(old.peer_nickname)
                  or (old.peer_sec_uid and row.get("peer_sec_uid")!=old.peer_sec_uid)):
                continue
            else:
                old.peer_nickname=row["peer_nickname"]
            session.add(old)
        session.commit()
