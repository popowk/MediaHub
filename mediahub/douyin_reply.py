"""Existing manual Douyin conversations. No profile navigation or UI typing."""
from __future__ import annotations


def matches_peer(row, uid, sec_uid):
    # Reject conflicting identifiers even if one field happens to match.
    pairs = [(str(row.get(k) or ""), str(v or ""))
             for k, v in (("peer_uid", uid), ("peer_sec_uid", sec_uid))]
    checks = [actual == expected for actual, expected in pairs if actual and expected]
    return bool(checks) and all(checks)


async def send_existing(client, conv_id, short_id, ticket, uid, sec_uid, content):
    """Use the existing CreatorHub client and only the selected 1:1 thread."""
    if not conv_id or not (uid or sec_uid):
        return False, "target_resolution_failed:请重新同步私信会话"
    if not short_id or not ticket:
        rows = await client.fetch_dm_conversations()
        candidates = [r for r in (rows or []) if isinstance(r, dict)
                      and str(r.get("conv_id") or "") == conv_id]
        if len(candidates) != 1 or not matches_peer(candidates[0], uid, sec_uid):
            return False, client.last_error or "target_resolution_failed:未能确认原会话"
        row = candidates[0]
        fresh = str(row.get("conv_short_id") or "")
        if (row.get("conv_type") not in (None, 1, "1") or
                (short_id and fresh != short_id)):
            return False, "target_resolution_failed:会话标识已变更"
        short_id, ticket = fresh, row.get("ticket")
    if not short_id or not ticket:
        return False, "target_resolution_failed:会话信息不全，请同步私信"
    try:
        return await client.send_dm(conv_id, short_id, ticket, content)
    except Exception:
        # A transport failure after dispatch must never cause another write.
        return False, "write_uncertain:请先核对抖音会话"


# Applied after the released Channels patch. Keep queue, idempotency, rate,
# proxy, account-environment and write gates intact. Only manual replies to
# an existing conversation use this path, including deferred task execution.
EDITS = (
    ('''            action = t.action
            target_uid, target_sec_uid, content = t.target_uid, t.target_sec_uid, t.content''',
     '''            action = t.action
            target_uid, target_sec_uid, content = t.target_uid, t.target_sec_uid, t.content
            exact_reply = (platform == "douyin" and action == "send_dm"
                           and bool(t.conv_id) and t.source_rule_id is None)
            if exact_reply:
                dy_write_mode = "api"
                api_only = True'''),
    ('''            if action == "send_dm" and platform == "douyin":
                _convs = s.exec(select(DmConversation).where(''',
     '''            if exact_reply:
                from mediahub.douyin_reply import matches_peer
                matches = s.exec(select(DmConversation).where(
                    DmConversation.account_id == account_id,
                    DmConversation.platform == "douyin",
                    DmConversation.conv_id == dm_conv_id).limit(2)).all()
                meta = _loads(matches[0].raw_json) if len(matches) == 1 else {}
                if (acc.platform != platform or acc.status != "active" or len(matches) != 1
                        or not isinstance(meta, dict)
                        or (acc.uid and meta.get("self_uid") and str(meta["self_uid"]) != str(acc.uid))
                        or not matches_peer({"peer_uid": matches[0].peer_uid,
                                             "peer_sec_uid": matches[0].peer_sec_uid},
                                            target_uid, target_sec_uid)
                        or str(meta.get("conversation_type") or 1) != "1"):
                    t.status = "failed"
                    t.error = "target_resolution_failed:请核对抖音私信会话"
                    s.add(t); s.commit()
                    return {"ok": False, "error": t.error}
                dm_short_id, dm_ticket = matches[0].conv_short_id, matches[0].ticket
            elif action == "send_dm" and platform == "douyin":
                _convs = s.exec(select(DmConversation).where('''),
    ('''                        elif action == "send_dm":
                            ok, err = await _send_new_or_existing_dm(client)''',
     '''                        elif exact_reply:
                            from mediahub.douyin_reply import send_existing
                            ok, err = await send_existing(client, dm_conv_id, dm_short_id,
                                                          dm_ticket, target_uid, target_sec_uid, content)
                        elif action == "send_dm":
                            ok, err = await _send_new_or_existing_dm(client)'''),
)
