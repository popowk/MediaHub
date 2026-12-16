"""Handle native Xiaohongshu unread response without inventing messages."""
def unread_counts(payload):
    if not isinstance(payload,dict) or payload.get("success") is False or str(payload.get("code","0")) not in ("0",""):
        return {}
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return {}
    for key in ("unread","unread_map","result"):
        if isinstance(data.get(key),dict):
            data=data[key]
            break
    result={}
    for key,value in data.items():
        if isinstance(value,dict):
            value=value.get("count",value.get("unread_count"))
        # Original CreatorHub also accepts decimal-string counts. Keep strict
        # bounds, reject booleans/floats and never infer missing counts as zero.
        if isinstance(value,str) and 1<=len(value)<=6 and value.isascii() and value.isdecimal():
            value=int(value)
        if isinstance(key,str) and 0<len(key)<=512 and type(value) is int and 0<=value<=100000:
            result[key]=value
    return result


def explicit_count(value):
    if isinstance(value,dict):
        value=value.get("count",value.get("unread_count"))
    if isinstance(value,str) and 1<=len(value)<=6 and value.isascii() and value.isdecimal():
        value=int(value)
    return value if type(value) is int and 0<=value<=100000 else None


def conversation_unread(item, counts, peer, conv):
    """A native unread map takes priority over an older conversation preview."""
    observed={explicit_count(counts[k]) for k in {peer,conv} if k and k in counts}
    observed.discard(None)
    if len(observed)==1:
        return observed.pop()
    if len(observed)>1:
        return None
    return explicit_count(item.get("unread_count"))


def native_chat_unread_edge(cache, rows):
    """Recognize account-scoped chat-list badge increases without writing a badge.

    The separate unread response and guarded sync remain authoritative. Missing
    data is not zero and conflicting duplicate rows are not usable evidence.
    """
    counts={}
    conflicting=set()
    for row in rows:
        if not isinstance(row,dict) or row.get("group_chat") or row.get("is_group_chat"):
            continue
        ident=row.get("chat_id") or row.get("conversation_id") or row.get("chat_user_id") or row.get("peer_user_id")
        if type(ident) is int and ident>0:
            ident=str(ident)
        if not isinstance(ident,str) or not ident.strip() or len(ident)>512:
            continue
        count=explicit_count(row.get("unread_count"))
        if count is None:
            continue
        if ident in counts and count!=counts[ident]:
            conflicting.add(ident)
        counts[ident]=count
    for ident in conflicting:
        counts.pop(ident,None)
    previous=cache.setdefault("native_chat_unread",{})
    # The resident cache belongs to the observed page. Bound it to prevent
    # unbounded retention, while retaining absent entries across partial lists.
    increased=False
    for ident,count in counts.items():
        increased |= count>previous.pop(ident,0)
        previous[ident]=count
    while len(previous)>2048:
        previous.pop(next(iter(previous)))
    return increased


def apply_native_unread(account_id, counts, previous):
    """Update known scoped conversation badges from explicit platform counts.
    A new positive count wakes guarded history collection; no synthetic messages.
    """
    from app.db import get_session
    from app.models import DmConversation
    from app import runtime
    from sqlmodel import select
    changes=[]
    # Only explicit native identifiers can affect local badges. Keep each
    # query below SQLite's conservative parameter ceiling (two IN clauses),
    # and use the complete map to detect conflicting peer/conversation aliases.
    keys=list(counts)
    if not keys:
        return False
    seen=set()
    with get_session() as db:
        for start in range(0,len(keys),200):
            batch=keys[start:start+200]
            rows=db.exec(select(DmConversation).where(
                DmConversation.account_id==account_id,DmConversation.platform=="xhs",
                DmConversation.peer_uid.in_(batch) | DmConversation.conv_id.in_(batch))).all()
            for row in rows:
                # A row can match both aliases in different chunks. Its
                # persistent primary key, not the peer name, identifies it.
                if row.id in seen:
                    continue
                seen.add(row.id)
                count=conversation_unread({},counts,row.peer_uid,row.conv_id)
                if count is None:
                    continue
                # Repair stale snapshots even if the native count did not change.
                if row.unread_count!=count:
                    row.unread_count=count
                    db.add(row)
                    changes.append((row.conv_id,count))
        if changes:
            db.commit()
    if runtime.im_receiver is not None:
        for conv_id,count in changes:
            runtime.im_receiver.publish(account_id,{"type":"unread","account_id":account_id,
                "conv_id":conv_id,"unread_count":count})
    return any(value>previous.get(key,0) for key,value in counts.items())
