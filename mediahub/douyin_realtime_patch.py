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

def transform(raw, *, expected=None):
    # Keep migration validation for the older upstream revision intact.
    stages=(EDITS,RECEIVER_STATUS_EDITS,REPLAY_STATUS_EDITS) if expected in (None,SHA) else (EDITS,)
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
