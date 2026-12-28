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

# The native MessageBody parser also uses field 14 for sender_sec_uid.
# This is the sender's profile, never a shared video's author.
WS_CONTACT_EDITS=((
    '        "sender_uid": sender,\n        "text": _preview_text(content, msg_type),',
    '        "sender_uid": sender,\n        "sender_sec_uid": _s(_first(m, 14, b"")),\n        "text": _preview_text(content, msg_type),',
),)

def transform_ws(raw):
    return transform_staged(raw,WS_SHA,(WS_EDITS,WS_CONTACT_EDITS,WS_VISIBILITY),WS_PATH)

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


def douyin_profile_name(value):
    from .contact_details import clean_nickname
    name=clean_nickname(value)
    return "" if name.startswith("抖音用户（尾号 ") and name.endswith("，昵称待同步）") else name


def matching_profile(rows,conv,uid,peer):
    import json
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
    name=douyin_profile_name(row.get("peer_nickname"))
    return dict(row,peer_nickname=name) if name else None


def _secure_id(value):
    import re
    return value if isinstance(value,str) and re.fullmatch(r"[a-zA-Z0-9_-]{8,256}",value) else ""


_CONTACT_PREFIX="[MediaHub Douyin contact] "
_CONTACT_TIMES=("nickname_read_ms","nickname_resolved_ms","nickname_committed_ms")


def relay_contact_trace(logger,line):
    """Relay only a local message reference and one clock sample per stage."""
    import json
    import re
    from .diagnostics import task_detail
    if not isinstance(line,str) or not line.startswith(_CONTACT_PREFIX):
        return False
    # An invalid private diagnostic must not fall through to the raw launcher log.
    if len(line)>256:
        return True
    try:
        data=json.loads(line[len(_CONTACT_PREFIX):])
    except (TypeError,ValueError,RecursionError):
        return True
    if not isinstance(data,dict):
        return True
    fields=set(data)-{"account_id","nickname_trace"}
    if len(fields)!=1 or not fields.issubset(_CONTACT_TIMES):
        return True
    name=fields.pop()
    account,trace,stamp=data.get("account_id"),data.get("nickname_trace"),data.get(name)
    if (type(account) is not int or not 0<account<2**31 or not isinstance(trace,str)
            or not re.fullmatch(r"[a-f0-9]{16}",trace) or type(stamp) is not int or not 0<stamp<=10**15):
        return True
    task_detail(logger,"dm_delivery","dispatch" if name=="nickname_read_ms" else "finished",
                platform="douyin",**data)
    return True


def _contact_time(account,details,field,stamp=None):
    import json
    import time
    if len(details)<3 or not details[2]:
        return
    try:
        stamp=time.time_ns()//1_000_000 if stamp is None else stamp
        print(_CONTACT_PREFIX+json.dumps({"account_id":account,"nickname_trace":details[2],
              field:stamp},separators=(",",":")),flush=True)
    except (OSError,ValueError):
        pass


def schedule_contact(receiver,account_id,message):
    """Coalesce fresh incoming peers, preserving arrivals during a lookup."""
    import asyncio
    import time
    if not verified_empty_incoming(message) or abs(time.time()-message["create_time"])>120:
        return
    loop=asyncio.get_running_loop()
    state=receiver._accts.get(account_id)
    if not state:
        return
    conv=message["conv_id"]
    pending=state.setdefault("contact_pending",{})
    details=state.setdefault("contact_details",{})
    if len(pending)>=20 and conv not in pending:
        return
    sec=_secure_id(message.get("sender_sec_uid"))
    if conv in pending and (pending[conv]!=message["sender_uid"] or
            (sec and details[conv][0] and details[conv][0]!=sec)):
        return
    previous=details.get(conv,("","",""))
    # Reference the exact persisted message, including its unique server message ID.
    # Prefer the frame which supplied the secure peer ID used by a targeted read.
    trace=previous[2]
    if (not trace or (sec and not previous[0])) and message.get("server_msg_id"):
        try:
            from .dm_queue import message_identity
            trace=message_identity({"platform":"douyin","account_id":account_id,
                                    "conv_id":conv,"msg_id":message["server_msg_id"]})[:16]
        except Exception:
            trace=""  # Optional timing cannot stop an existing contact lookup.
    pending[conv]=message["sender_uid"]
    details[conv]=(sec or previous[0],str(message.get("conv_short_id") or ""),trace)
    if state.get("contact_task"):
        return

    async def run():
        try:
            while pending and receiver._accts.get(account_id) is state:
                await asyncio.sleep(.25)
                if receiver._accts.get(account_id) is not state:
                    return
                batch=dict(pending)
                info=dict(details)
                pending.clear()
                details.clear()
                try:
                    await _fill_contacts(receiver,account_id,state,batch,info)
                except Exception:
                    # A failed optional profile read must not disrupt delivery.
                    continue
        finally:
            state.pop("contact_task",None)
    state["contact_task"]=loop.create_task(run())


async def _fill_contacts(receiver,account_id,state,batch=None,info=None,*,snapshot_only=False):
    import asyncio
    import json
    import time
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
        targets={}
        info=info or {}
        now=asyncio.get_running_loop().time()
        due={k:v for k,v in state.get("peer_due",{}).items() if v>now}
        state["peer_due"]=due
        for conv,peer in (batch if batch is not None else state["contact_pending"]).items():
            if not peer or direct_peer(conv,uid)!=peer:
                continue
            old=conversation(session,conv)
            old_uid=str(old.peer_uid or "") if old else ""
            old_sec=(old.peer_sec_uid or "") if old else ""
            if old_uid and old_uid!=peer or old_uid==peer and douyin_profile_name(old.peer_nickname):
                continue
            sec,short=info.get(conv,("",""))[:2]
            if old_sec and (not _secure_id(old_sec) or sec and old_sec!=sec):
                continue
            # Without a verified UID the stored secure ID is a constraint. Only
            # the live sender or an owned snapshot can establish a new binding.
            sec=sec or (old_sec if old_uid==peer else "")
            if not snapshot_only and sec and (conv,sec) in due:
                continue
            if sec and not snapshot_only:
                targets[conv]=(sec,short)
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

    # One targeted profile batch is enough for a new sender, even when
    # the conversation list has not caught up with the live push.
    if targets:
        for conv,(sec,short) in targets.items():
            due[conv,sec]=now+12
        kind=OperationKind.READ_LIGHT
    else:
        if now<state.get("contact_due",0):
            return
        state["contact_due"]=now+25
        kind=OperationKind.READ_HEAVY

    async def read():
        async with client.session_scope():
            read_ms=time.time_ns()//1_000_000
            for conv in targets or needed:
                _contact_time(account_id,info.get(conv,()),"nickname_read_ms",read_ms)
            if not targets:
                rows=await client.fetch_dm_conversations()
                return rows,client.last_error or ""
            ids=[sec for sec,_ in targets.values()]
            profiles=await client.fetch_im_user_profiles(list(dict.fromkeys(ids)))
            if client.last_error:
                return [],client.last_error
            rows=[]
            for conv,(sec,short) in targets.items():
                if ids.count(sec)!=1:
                    continue
                profile=profiles.get(sec) or {}
                profile_uid=str(profile.get("uid") or "")
                if (profile.get("sec_uid")!=sec or profile_uid and profile_uid!=needed[conv]
                        or not douyin_profile_name(profile.get("nickname"))):
                    continue
                rows.append(dict(conv_id=conv,peer_uid=needed[conv],peer_sec_uid=sec,
                    peer_nickname=profile["nickname"],peer_avatar=profile.get("avatar") or "",
                    conv_short_id=short if short.isdecimal() else "",
                    raw_json=json.dumps({"self_uid":uid,"last_sender_uid":needed[conv]})))
            return rows,""

    rows,error=await asyncio.wait_for(runtime.engine.guarded_read_pair(
        account_id,kind,f"dm:{account_id}",read,empty_result=[]),7)
    if error or receiver._accts.get(account_id) is not state:
        return
    remaining=dict(needed)
    written=[]
    with get_session() as session:
        acc=session.get(DouyinAccount,account_id)
        if not acc or (acc.platform,acc.status,str(acc.uid),acc.login_revision)!=("douyin","active",uid,revision):
            return
        for conv,peer in needed.items():
            row=matching_profile(rows,conv,uid,peer)
            if not row:
                continue
            sender_sec=info.get(conv,("",""))[0]
            if sender_sec and row.get("peer_sec_uid")!=sender_sec:
                continue
            _contact_time(account_id,info.get(conv,()),"nickname_resolved_ms")
            remaining.pop(conv,None)
            old=conversation(session,conv)
            if old is None:
                if conv in targets:
                    from app.models import DmMessage
                    latest=session.exec(select(DmMessage).where(
                        DmMessage.platform=="douyin",DmMessage.account_id==account_id,
                        DmMessage.conv_id==conv).order_by(DmMessage.create_time.desc(),DmMessage.id.desc())).first()
                    if not latest or latest.direction!="in":
                        continue
                    row.update(last_text=latest.text,last_time=latest.create_time,unread_count=1)
                old=DmConversation(platform="douyin",account_id=account_id,fetched_at=datetime.now(timezone.utc).replace(tzinfo=None),**row)
            else:
                old_uid=str(old.peer_uid or "")
                sec=_secure_id(row.get("peer_sec_uid"))
                name=douyin_profile_name(old.peer_nickname)
                if (old_uid and old_uid!=peer or old.peer_sec_uid and old.peer_sec_uid!=sec
                        or old_uid==peer and name
                        or not old_uid and not sec and clean_nickname(old.peer_nickname)):
                    continue
                # A real existing name bound by the same secure ID stays intact.
                # An unbound old label or a waiting placeholder can be refreshed.
                if not (name and old.peer_sec_uid and old.peer_sec_uid==sec):
                    old.peer_nickname=row["peer_nickname"]
                old.peer_uid=peer
                if not old.peer_sec_uid and sec:
                    old.peer_sec_uid=sec
            session.add(old)
            written.append(conv)
        session.commit()
        committed_ms=time.time_ns()//1_000_000
        for conv in written:
            _contact_time(account_id,info.get(conv,()),"nickname_committed_ms",committed_ms)
    # Mixed batches can contain an older frame without a sender profile.
    # Keep the ordinary guarded snapshot as a bounded fallback for those
    # threads. A blocked or failed operation never triggers another read.
    if targets and remaining and receiver._accts.get(account_id) is state:
        await _fill_contacts(receiver,account_id,state,remaining,info,snapshot_only=True)


def visibility(ext,conv,uid,sender,kind,content):
    """Return only a local disposition. Never retain the platform's audience list."""
    import json
    import re
    if not isinstance(conv,str) or not isinstance(ext,dict):
        return ""
    pair=conv.split(":")
    if (len(pair)!=4 or pair[:2]!=["0","1"] or pair[2]==pair[3]
            or not all(re.fullmatch(r"[1-9][0-9]{5,23}",v) for v in pair[2:])
            or uid not in pair[2:] or sender not in pair[2:]):
        return ""
    for key in ("s:invisible","s:visible"):
        value=ext.get(key)
        if not isinstance(value,str) or not value or len(value)>64:
            continue
        ids={part.strip() for part in value.split(",")}
        if ids.issubset(pair[2:]) and ((uid in ids)==(key=="s:invisible")):
            return "hidden"
    if kind==1 and ext.get("a:is_server")=="true" and ext.get("s:do_not_increase_unread")=="true":
        if not content or len(content)>8192:
            return ""
        try:
            data=json.loads(content)
        except (ValueError,TypeError,RecursionError):
            return ""
        if (isinstance(data,dict) and not data.get("text") and not data.get("push_detail")
                and data.get("tips") in ("智能客服接待结束","智能客服接待结束 {{1}}")):
            return "service_end"
    return ""


PB_PATH="app/browser/douyin_im_pb.py"
PB_SHA="369ac84521788b90eee9631f73a4c51b629037db"
PB_VISIBILITY=(('            mm = _msg_from_body(v)', '''            mm = _msg_from_body(v)
            if mm:
                from mediahub.douyin_realtime_patch import visibility
                disposition = visibility(_ext_map(_get_fields(v)), mm["conv_id"], self_uid,
                                         mm["sender_uid"], mm["msg_type"], mm["content"])
                if disposition:
                    mm["_mh_visibility"] = disposition'''),)

WS_VISIBILITY=(('    msg_type = _first(m, 6) or 0', '''    msg_type = _first(m, 6) or 0
    from .douyin_im_pb import _ext_map
    from mediahub.douyin_realtime_patch import visibility
    if visibility(_ext_map(m), conv_id, self_uid, sender, msg_type, content):
        # Service notices are rendered by history, never as a live customer DM.
        return []'''),)


def repair_history_visibility(source):
    target=source_file(source,PB_PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform_staged(raw,PB_SHA,(PB_VISIBILITY,),PB_PATH)
    return replace_source(target,raw,changed) if status=="applied" else status
