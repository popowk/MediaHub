"""Content-free and rate-limited native Xiaohongshu DM diagnostics."""
from collections import OrderedDict
import json
import time

PREFIX = "[MediaHub XHS DM] "
TRIGGERS = ("push", "reconnect", "scheduled", "manual")
SIGNALS = ("websocket_message", "unread_map_rise", "chat_badge_rise",
           "chat_frontier_advance", "socket_connected", "socket_disconnected")
OUTCOMES = ("no_new_messages", "received", "deferred", "failed", "unconfirmed")
LIST_STATES = ("observed", "refreshed", "unconfirmed", "guarded", "cooldown")
HISTORY_KEYS = ("dm_histories", "dm_failed", "dm_partial")
DEFERRALS = ("kind_gap", "operation_pacing", "network_backoff", "cooldown",
             "probe_gap", "probe_only", "quiet_hours", "session_rest",
             "account_missing", "auth_required", "proxy_unavailable",
             "manual_review_required", "busy", "already_running", "unknown")
_WINDOW = 30
_MAX_KEYS = 512
_recent = OrderedDict()


def _read_details(data):
    # All three counters travel together. Invalid data is never forwarded.
    stats = {}
    if any(k in data for k in HISTORY_KEYS):
        if not all(type(data.get(k)) is int and 0 <= data[k] <= 10000 for k in HISTORY_KEYS):
            return {}
        if data["dm_failed"] + data["dm_partial"] > data["dm_histories"]:
            return {}
        stats = {k:data[k] for k in HISTORY_KEYS}
    if data.get("dm_list") in LIST_STATES:
        stats["dm_list"] = data["dm_list"]
    return stats


def _payload(account, phase, tag, count=None, reason=None, details=None):
    if type(account) is not int or not 0 < account < 2**31:
        return None
    stats = _read_details(details or {})
    if stats and (phase not in ("received", "unconfirmed", "no_new_messages")
                  or ("dm_list" in stats and tag != "push")):
        return None
    if phase == "signal" and tag in SIGNALS and count is None and reason is None:
        return {"account_id":account,"native_phase":phase,"native_reason":tag}
    if phase == "queued" and tag in TRIGGERS[:2] and count is None and reason is None:
        return {"account_id":account,"native_phase":phase,"native_trigger":tag}
    if phase in OUTCOMES and tag in TRIGGERS:
        result={"account_id":account,"native_phase":phase,"native_trigger":tag,**stats}
        if phase == "received" and type(count) is int and 1 <= count <= 10000 and reason is None:
            result["events"]=count
            return result
        if phase == "deferred" and count is None and reason in DEFERRALS:
            result["defer_reason"]=reason
            return result
        if phase == "unconfirmed" and stats and count is None and reason is None:
            return result
        if phase in ("no_new_messages", "failed") and count is None and reason is None:
            return result
    return None


def emit(account, phase, tag, count=None, reason=None, *, details=None):
    data=_payload(account,phase,tag,count,reason,details)
    if data is None:
        return
    # Tag bounds prevent variable keys from platform data. Keep dedup bounded
    # across accounts, and never suppress a real receipt behind an empty read.
    key=(account,phase,tag,data.get("dm_list"),bool(data.get("dm_failed")),bool(data.get("dm_partial")))
    now=time.monotonic()
    if now-_recent.get(key,float("-inf"))<_WINDOW:
        return
    _recent[key]=now
    _recent.move_to_end(key)
    while len(_recent)>_MAX_KEYS:
        _recent.popitem(last=False)
    try:
        print(PREFIX+json.dumps(data,separators=(",",":")),flush=True)
    except OSError:
        pass  # A disconnected diagnostics pipe must not affect inbox reads.


def emit_result(account, trigger, result=None, *, error="", deferred_reason=None):
    if deferred_reason is not None:
        reason = deferred_reason if deferred_reason in DEFERRALS else "unknown"
        emit(account,"deferred",trigger,reason=reason)
        return
    if not isinstance(result,dict) or result.get("ok") is not True or error:
        emit(account,"failed",trigger)
        return
    events=result.get("events")
    count=sum(1 for event in events if isinstance(event,dict) and event.get("type")=="message") if isinstance(events,list) else 0
    stats=_read_details(result)
    if count:
        emit(account,"received",trigger,min(10000,count),details=stats)
    elif (stats.get("dm_failed") or stats.get("dm_partial")
          or stats.get("dm_list") in ("unconfirmed","guarded","cooldown")):
        emit(account,"unconfirmed",trigger,details=stats)
    else:
        emit(account,"no_new_messages",trigger,details=stats)


def relay(logger, line):
    """Accept only our exact marker/schema, then use the unified DM log filter."""
    if not line.startswith(PREFIX) or len(line)>256:
        return False
    try:
        data=json.loads(line[len(PREFIX):])
    except ValueError:
        return False
    if not isinstance(data,dict):
        return False
    phase=data.get("native_phase")
    clean=_payload(data.get("account_id"),phase,data.get("native_reason" if phase=="signal" else "native_trigger"),
                   data.get("events"),data.get("defer_reason"),data)
    if clean is None or clean!=data:
        return False
    stage={"signal":"dispatch","queued":"dispatch","deferred":"deferred","failed":"failed"}.get(phase,"finished")
    logger.info("detail %s",json.dumps({"task":"dm_realtime","stage":stage,"platform":"xhs","source":"native",**clean},
                                      separators=(",",":")))
    return True
