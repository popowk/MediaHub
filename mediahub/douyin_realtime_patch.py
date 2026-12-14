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


def transform(raw, *, expected=None):
    return transform_staged(raw,expected or SHA,(EDITS,),PATH)


def repair_douyin_realtime(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    if status!="applied":
        return status
    return replace_source(target,raw,changed)
