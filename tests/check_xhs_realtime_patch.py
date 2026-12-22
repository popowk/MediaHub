"""Check the native push patch against the exact pinned checkout in CI."""
import ast
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

from mediahub.xhs_realtime_patch import PATCHES, transform, transform_unread, transform_native, transform_identity, transform_consistent_unread, transform_reconnect, reconnect_reload_due


async def test_coalescing(changed):
    tree=ast.parse(changed)
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="XhsDmAutomation")
    method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="_schedule_wake")
    namespace={"asyncio":asyncio}
    exec(compile(ast.Module(body=[method],type_ignores=[]),"<wake>","exec"),namespace)
    calls=[]
    entered=asyncio.Event()
    release=asyncio.Event()

    async def callback(account,reason):
        calls.append((account,reason))
        if len(calls)==1:
            entered.set()
            await release.wait()

    obj=SimpleNamespace(_wake_callback=callback,_pending_wakes={},_wake_tasks={},
        _realtime_status={},_wake_signals={},cfg=SimpleNamespace(engine=SimpleNamespace(xhs_dm_realtime_enabled=True)))
    wake=namespace["_schedule_wake"]
    wake(obj,1,"push",delay=0.1)
    await asyncio.wait_for(entered.wait(),2)
    task=obj._wake_tasks[1]
    wake(obj,1,"push",delay=0.1)
    wake(obj,1,"push",delay=0.1)
    wake(obj,1,"reconnect",delay=5.0)
    assert obj._wake_tasks[1] is task and not task.cancelled()
    release.set()
    await asyncio.wait_for(task,2)
    assert calls==[(1,"push"),(1,"push")],calls
    assert not obj._wake_tasks and not obj._pending_wakes


async def test_push_interrupts_idle_reconnect(changed):
    cls=next(n for n in ast.parse(changed).body if isinstance(n,ast.ClassDef) and n.name=="XhsDmAutomation")
    method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="_schedule_wake")
    ns={"asyncio":asyncio}
    exec(compile(ast.Module(body=[method],type_ignores=[]),"<wake-priority>","exec"),ns)
    calls=[]
    async def callback(account,reason):
        calls.append((account,reason))
    obj=SimpleNamespace(_wake_callback=callback,_pending_wakes={},_wake_tasks={},
        _wake_signals={},_realtime_status={},cfg=SimpleNamespace(engine=SimpleNamespace(xhs_dm_realtime_enabled=True)))
    wake=ns["_schedule_wake"]
    wake(obj,1,"reconnect",delay=30)
    await asyncio.sleep(0)
    task=obj._wake_tasks[1]
    wake(obj,1,"push",delay=0.1)
    assert obj._wake_tasks[1] is task
    await asyncio.wait_for(task,2)
    assert calls==[(1,"push")],calls
    assert not obj._wake_tasks and not obj._pending_wakes and not obj._wake_signals
    # A reconnect without a push still follows the original delay.
    wake(obj,2,"reconnect",delay=0.1)
    await asyncio.wait_for(obj._wake_tasks[2],2)
    assert calls[-1]==(2,"reconnect")
    assert not obj._wake_signals


async def test_logout_suspends_pending_wake(changed):
    cls=next(n for n in ast.parse(changed).body if isinstance(n,ast.ClassDef) and n.name=="XhsDmAutomation")
    method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="_schedule_wake")
    ns={"asyncio":asyncio}
    exec(compile(ast.Module(body=[method],type_ignores=[]),"<logout-wake>","exec"),ns)
    calls=[]
    async def callback(account,reason):
        calls.append((account,reason))
    obj=SimpleNamespace(_wake_callback=callback,_pending_wakes={},_wake_tasks={},
        _wake_signals={},_realtime_status={1:{"state":"logged_out"}},cfg=SimpleNamespace(engine=SimpleNamespace(xhs_dm_realtime_enabled=True)))
    wake=ns["_schedule_wake"]
    wake(obj,1,"push",delay=0.1)
    wake(obj,1,"reconnect",delay=0.1)
    assert not obj._wake_tasks
    obj._realtime_status[1]={"state":"reconnecting"}
    wake(obj,1,"push",delay=0.1)
    await asyncio.sleep(0)
    task=obj._wake_tasks[1]
    obj._realtime_status[1]={"state":"logged_out"}
    await asyncio.wait_for(task,2)
    assert not calls and not obj._wake_tasks and not obj._pending_wakes and not obj._wake_signals
    obj._realtime_status[1]={"state":"connected","connected":True}
    wake(obj,1,"push",delay=0.1)
    await asyncio.wait_for(obj._wake_tasks[1],2)
    assert calls==[(1,"push")]


async def test_push_list_refresh(browser_source):
    """Exercise the pinned reader: a push after a cached 41 must reveal 42."""
    import json
    import time
    from typing import Any
    from mediahub.xhs_realtime_patch import PushListCheck
    methods={"_dict","_list","_json","_seconds","_message_text","parse_conversations",
             "fetch_conversations_in_page"}
    body=[node for node in ast.parse(browser_source).body
          if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in methods]
    async def safe_json(response):
        return response.payload
    url="https://www.xiaohongshu.com/chat"
    ns=dict(Any=Any,asyncio=asyncio,json=json,time=time,CHAT_URL=url,_page_cache=lambda p:p.cache,
            _path=lambda r:"chats",_safe_json=safe_json,_CHATS_PATH="chats",_UNREAD_PATH="unread",
            _READ_STATE_CONVS_JS="initial")
    exec(compile(ast.Module(body=body,type_ignores=[]),"<push-reader>","exec"),ns)

    def data(maximum):
        return {"data":{"chats":[{"chat_id":"conversation","chat_user_id":"peer","max_store_id":maximum}]}}
    class Page:
        def __init__(self):
            self.url=url
            self.visits=[]
            self.cache={"native_chats":data(41),"native_chats_at":time.monotonic()-1,
                        "dm_signal_at":time.monotonic(),"chats":[data(40)]}
        def on(self,name,callback):
            assert name=="response"
            self.listener=callback
        def remove_listener(self,name,callback):
            assert self.listener is callback
            self.listener=None
        async def goto(self,target,**kwargs):
            assert target==url
            self.visits.append(target)
            await self.listener(SimpleNamespace(status=200,payload=data(42)))
        async def evaluate(self,script):
            return data(41) if script=="initial" else True

    async def one(mode):
        page=Page()
        engine=SimpleNamespace(xhs_dm_monitor_enabled=True,xhs_dm_realtime_enabled=True,
                               xhs_dm_auto_reply_enabled=False)
        obj=SimpleNamespace(cfg=SimpleNamespace(engine=engine),_observer_pages={5:page},
                            _dm_refresh_at={},_logged_out_suspended=lambda _:False)
        if mode=="fresh":
            page.cache.update(native_chats=data(42),native_chats_at=time.monotonic())
        elif mode=="limited":
            obj._dm_refresh_at[5]=time.monotonic()
        elif mode=="rejected":
            page.cache["dm_rejected_at"]=time.monotonic()
        check=None if mode=="regular" else PushListCheck(obj,5)
        rows,error=await ns["fetch_conversations_in_page"](page,push_check=check)
        assert not error and page.listener is None,(mode,error)
        assert page.visits==([url] if mode=="stale" else [])
        if mode=="rejected":
            assert not rows and check.status=="guarded"
        else:
            assert json.loads(rows[0]["raw_json"])["max_store_id"]==(42 if mode in ("fresh","stale") else 41)
            if check:
                assert check.status=={"fresh":"observed","stale":"refreshed","limited":"cooldown"}[mode]
    await asyncio.gather(*(one(mode) for mode in ("regular","fresh","stale","limited","rejected")))


async def check_existing_reply(changed):
    """Run the actual repaired task method with a fake authorized client."""
    import json
    from contextlib import nullcontext
    from datetime import datetime
    from unittest.mock import Mock, AsyncMock
    method=next(n for n in ast.walk(ast.parse(changed)) if getattr(n,"name","")=="_execute_action_task_locked")
    for mode,scenario in (("browser","ok"),("hybrid","rejected"),("api","timeout"),
                          ("browser","wrong_peer"),("browser","deferred")):
        task=SimpleNamespace(status="pending",account_id=5,platform="douyin",action="send_dm",
                conv_id="selected",source_rule_id=None,target_uid="peer",target_sec_uid="sec",
                target_nick="fixture",content="offline",min_gap_seconds=60,done_at=None)
        account=SimpleNamespace(platform="douyin",status="active",storage_state="fixture",uid="self",
                                sec_uid="",identity_mode="legacy",proxy="")
        conv=SimpleNamespace(peer_uid="other" if scenario=="wrong_peer" else "peer",peer_sec_uid="sec",
                             raw_json="{}",conv_short_id="2",ticket="fixture")
        db=Mock()
        db.get.side_effect=lambda model,pk:account if model==2 else task
        db.exec.return_value.all.return_value=[conv]
        client=Mock()
        client.session_scope.return_value=nullcontext()
        client.send_dm=AsyncMock(return_value=(scenario=="ok","" if scenario=="ok" else "rejected"))
        if scenario=="timeout":client.send_dm.side_effect=TimeoutError()
        ns=dict(get_session=lambda:nullcontext(db),AccountActionTask=1,DouyinAccount=2,DmConversation=Mock(),
                OperationKind=Mock(),select=Mock(),_loads=json.loads,datetime=datetime,
                douyin_client_environment=lambda _: {},dy_cookie_from_state=lambda _: "fixture",
                DouyinClient=Mock(return_value=client),send_dm=AsyncMock())
        exec("from __future__ import annotations\n"+ast.unparse(method),ns)
        engine=Mock()
        engine._douyin_write_mode.return_value=mode
        engine._task_deferral.return_value=None
        engine._native_write_environment_error.return_value=""
        engine._proxy_bad.return_value=False
        engine._action_gate_error.return_value="wait" if scenario=="deferred" else ""
        engine.risk.record_failure.return_value=None
        await ns["_execute_action_task_locked"](engine,7)
        ns["send_dm"].assert_not_awaited()
        engine.browser.identity_for.assert_not_called()
        if scenario in ("wrong_peer","deferred"):
            client.send_dm.assert_not_awaited()
        else:
            client.send_dm.assert_awaited_once_with("selected","2","fixture","offline")
        assert task.status=={"ok":"done","rejected":"failed","timeout":"uncertain",
                            "wrong_peer":"failed","deferred":"pending"}[scenario],scenario


def main(root):
    from mediahub import xhs_auto_notifications as auto
    from mediahub.source_patch import transform_staged
    source=(root/auto.PATH).read_bytes()
    for ending in (b"\n",b"\r\n"):
        raw=source.replace(b"\r\n",b"\n").replace(b"\n",ending)
        previous,state=transform_staged(raw,auto.SHA,(((auto.FASTAPI_IMPORT,auto.FASTAPI_IMPORT+", Request"),
                                         (auto.ANCHOR,auto.HANDLER+auto.ANCHOR)),))
        assert state=="applied"
        changed,state=auto.transform(previous)
        assert state=="applied"
        assert auto.transform(raw)==(changed,"applied")
        assert auto.transform(changed)==(None,"already_fixed")
        assert auto.transform(previous+b"# local edit")== (None,"skipped_unrecognized_source")
        assert changed.count(auto.DOUYIN_ROUTE.encode())==changed.count(auto.ROUTE.encode())==1
        compile(changed,auto.PATH,"exec")
    for relative,sha,edits in PATCHES:
        raw=(root/relative).read_bytes()
        changed,status=transform(raw,sha,edits)
        assert status=="applied",(relative,status)
        assert transform(changed,sha,edits)==(None,"already_fixed")
        assert transform(raw+b"\n# modified\n",sha,edits)==(None,"skipped_unrecognized_source")
        if relative.endswith("dm_automation.py"):
            upgraded,status=transform_native(changed,sha,edits,relative)
            assert status=="applied"
            assert transform_native(raw,sha,edits,relative)==(upgraded,"applied")
            assert transform_native(upgraded,sha,edits,relative)==(None,"already_fixed")
            assert transform_native(upgraded+b"\n# local edit\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
            assert b"apply_native_unread(account_id, counts, previous)" in upgraded
            old_release,status=transform_unread(raw,sha,edits,relative)
            assert status=="applied"
            assert transform_native(old_release,sha,edits,relative)==(upgraded,"applied")
            assert b'item["peer_nickname"] = preserve_nickname(item, old)' in upgraded
            current,state=transform_identity(upgraded,sha,edits,relative)
            assert state=="applied"
            assert b"merge_verified_peer(item, old)" in current
            assert transform_identity(raw,sha,edits,relative)==(current,"applied")
            assert transform_identity(current,sha,edits,relative)==(None,"already_fixed")
            asyncio.run(test_coalescing(current))
        else:
            current,state=transform_identity(changed,sha,edits,relative)
            assert state=="applied"
            assert b"xhs_peer_name(item, peer_uid)" in current
            assert b"xhs_message_direction(sender, receiver, peer_uid, self_uid)" in current
            assert transform_identity(raw,sha,edits,relative)==(current,"applied")
            assert transform_identity(current,sha,edits,relative)==(None,"already_fixed")
        final,state=transform_consistent_unread(current,sha,edits,relative)
        assert state=="applied",(relative,state)
        assert transform_consistent_unread(raw,sha,edits,relative)==(final,"applied")
        assert transform_consistent_unread(final,sha,edits,relative)==(None,"already_fixed")
        assert transform_consistent_unread(final+b"\n# changed\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
        if relative.endswith("dm_automation.py"):
            assert b'not item.get("unread_observed", True)' in final
        else:
            assert b"conversation_unread(item, unread_map, peer_uid, conv_id)" in final
        recovered,state=transform_reconnect(final,sha,edits,relative)
        if relative.endswith("dm_automation.py"):
            assert state=="applied",(relative,state)
            assert transform_reconnect(raw,sha,edits,relative)==(recovered,"applied")
            assert transform_reconnect(recovered,sha,edits,relative)==(None,"already_fixed")
            assert transform_reconnect(recovered+b"\n# changed\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
            cls=next(n for n in ast.parse(recovered).body if isinstance(n,ast.ClassDef) and n.name=="XhsDmAutomation")
            method=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="postpone")
            ns={}
            exec(compile(ast.Module(body=[method],type_ignores=[]),"<postpone>","exec"),ns)
            obj=SimpleNamespace(_logged_out_suspended=lambda _:True,_next_poll={1:99999})
            ns["postpone"](obj,1,now=10)
            assert obj._next_poll=={1:99999}
            assert b'self._active_sockets.pop(account_id, None)' in recovered
        else:
            assert recovered is None and state=="already_fixed"
        latest=recovered if recovered is not None else final
        from mediahub.xhs_realtime_patch import transform_partial_history
        partial,state=transform_partial_history(latest,sha,edits,relative)
        if relative.endswith("dm_automation.py"):
            assert state=="applied",(relative,state)
            assert transform_partial_history(raw,sha,edits,relative)==(partial,"applied")
            assert transform_partial_history(partial,sha,edits,relative)==(None,"already_fixed")
            assert b"if stored_conv and frontier_complete:" in partial
            assert b"for msg_id in incoming_ids if frontier_complete else ():" in partial
            assert b"if bool(self.cfg.engine.xhs_dm_auto_reply_enabled):" in partial
            assert transform_partial_history(partial+b"\n# changed\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
        else:
            assert partial is None and state=="already_fixed"
        # All previously released complete patch stages must upgrade directly
        # to identical current bytes, including Windows line endings.
        historical=[raw,changed,current,final]
        if relative.endswith("dm_automation.py"):
            historical.extend([old_release,upgraded])
        for earlier in historical:
            for newline in (b"\n",b"\r\n"):
                variant=earlier.replace(b"\r\n",b"\n").replace(b"\n",newline)
                expected=latest.replace(b"\r\n",b"\n").replace(b"\n",newline)
                result=transform_reconnect(variant,sha,edits,relative)
                assert result==((None,"already_fixed") if variant==expected else (expected,"applied")),(relative,result[1])
                assert transform_reconnect(variant+b"# user change"+newline,sha,edits,relative)==(None,"skipped_unrecognized_source")
        final_partial=partial if partial is not None else latest
        for earlier in historical+[latest]:
            for newline in (b"\n",b"\r\n"):
                variant=earlier.replace(b"\r\n",b"\n").replace(b"\n",newline)
                expected=final_partial.replace(b"\r\n",b"\n").replace(b"\n",newline)
                assert transform_partial_history(variant,sha,edits,relative)==((None,"already_fixed") if variant==expected else (expected,"applied"))
        from mediahub.xhs_realtime_patch import transform_wake_priority
        priority,state=transform_wake_priority(final_partial,sha,edits,relative)
        if relative.endswith("dm_automation.py"):
            assert state=="applied",(relative,state)
            assert transform_wake_priority(raw,sha,edits,relative)==(priority,"applied")
            assert transform_wake_priority(priority,sha,edits,relative)==(None,"already_fixed")
            assert transform_wake_priority(priority+b"\n# changed\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
            for earlier in historical+[latest,final_partial]:
                for newline in (b"\n",b"\r\n"):
                    variant=earlier.replace(b"\r\n",b"\n").replace(b"\n",newline)
                    expected=priority.replace(b"\r\n",b"\n").replace(b"\n",newline)
                    assert transform_wake_priority(variant,sha,edits,relative)==(expected,"applied")
            asyncio.run(test_push_interrupts_idle_reconnect(priority))
            asyncio.run(test_coalescing(priority))
            from mediahub.xhs_realtime_patch import transform_logout_wake
            guarded,state=transform_logout_wake(priority,sha,edits,relative)
            assert state=="applied",(relative,state)
            assert transform_logout_wake(raw,sha,edits,relative)==(guarded,"applied")
            assert transform_logout_wake(guarded,sha,edits,relative)==(None,"already_fixed")
            assert transform_logout_wake(guarded+b"\n# changed\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
            assert transform_logout_wake(priority.replace(b"\n",b"\r\n"),sha,edits,relative)==(guarded.replace(b"\n",b"\r\n"),"applied")
            from mediahub.xhs_realtime_patch import transform_chat_badge_wake
            badge,state=transform_chat_badge_wake(guarded,sha,edits,relative)
            assert state=="applied",state
            assert transform_chat_badge_wake(raw,sha,edits,relative)==(badge,"applied")
            assert transform_chat_badge_wake(badge,sha,edits,relative)==(None,"already_fixed")
            assert transform_chat_badge_wake(guarded.replace(b"\n",b"\r\n"),sha,edits,relative)==(badge.replace(b"\n",b"\r\n"),"applied")
            compile(badge,relative,"exec")
            assert b"if unread_increased or frontier_advanced:" in badge
            assert b"unread_increased = native_chat_unread_edge(cache, rows)" in badge
            from mediahub.xhs_realtime_patch import transform_traced
            traced,state=transform_traced(badge,sha,edits,relative)
            assert state=="applied",state
            assert transform_traced(raw,sha,edits,relative)==(traced,"applied")
            assert transform_traced(traced,sha,edits,relative)==(None,"already_fixed")
            assert transform_traced(badge.replace(b"\n",b"\r\n"),sha,edits,relative)==(traced.replace(b"\n",b"\r\n"),"applied")
            compile(traced,relative,"exec")
            for signal in (b"websocket_message",b"unread_map_rise",b"chat_badge_rise",b"socket_connected",b"socket_disconnected"):
                assert signal in traced,signal
            asyncio.run(test_logout_suspends_pending_wake(traced))
            asyncio.run(test_push_interrupts_idle_reconnect(traced))
            asyncio.run(test_coalescing(traced))
            asyncio.run(test_push_interrupts_idle_reconnect(guarded))
            asyncio.run(test_coalescing(guarded))
        else:
            assert priority is None and state=="already_fixed"
        from mediahub.xhs_realtime_patch import transform_push_list
        previous=traced if relative.endswith("dm_automation.py") else final
        fresh,state=transform_push_list(previous,sha,edits,relative)
        assert state=="applied",(relative,state)
        assert transform_push_list(raw,sha,edits,relative)==(fresh,"applied")
        assert transform_push_list(fresh,sha,edits,relative)==(None,"already_fixed")
        assert transform_push_list(previous+b"\n# unrelated edit\n",sha,edits,relative)==(None,"skipped_unrecognized_source")
        assert transform_push_list(previous.replace(b"\n",b"\r\n"),sha,edits,relative)==(fresh.replace(b"\n",b"\r\n"),"applied")
        if relative.endswith("dm_automation.py"):
            assert b'if trigger == "push" and not global_baseline and not self.cfg.engine.xhs_dm_auto_reply_enabled:' in fresh
            assert b'history_failed += 1' in fresh and b'history_partial += 1' in fresh
            asyncio.run(test_logout_suspends_pending_wake(fresh))
            asyncio.run(test_push_interrupts_idle_reconnect(fresh))
            asyncio.run(test_coalescing(fresh))
        else:
            asyncio.run(test_push_list_refresh(fresh))
        assert not reconnect_reload_due(True,{"state":"reconnecting","connected":False},100,219)
        assert reconnect_reload_due(True,{"state":"reconnecting","connected":False},100,220)
        assert not reconnect_reload_due(True,{"state":"connected","connected":True},100,1000)
        assert not reconnect_reload_due(True,{"state":"logged_out","connected":False},100,1000)
        assert not reconnect_reload_due(False,{"state":"reconnecting","connected":False},100,1000)
    from mediahub.xhs_realtime_patch import MONITOR_PATH, transform_monitor
    raw=(root/MONITOR_PATH).read_bytes()
    monitor,state=transform_monitor(raw)
    assert state=="applied"
    assert transform_monitor(monitor)==(None,"already_fixed")
    assert transform_monitor(raw+b"\n# changed\n")== (None,"skipped_unrecognized_source")
    assert transform_monitor(raw.replace(b"\n",b"\r\n"))==(monitor.replace(b"\n",b"\r\n"),"applied")
    from mediahub.xhs_realtime_patch import transform_monitor_traced
    traced,state=transform_monitor_traced(monitor)
    assert state=="applied",state
    assert transform_monitor_traced(raw)==(traced,"applied")
    assert transform_monitor_traced(traced)==(None,"already_fixed")
    assert transform_monitor_traced(monitor.replace(b"\n",b"\r\n"))==(traced.replace(b"\n",b"\r\n"),"applied")
    assert b"emit_result(account_id, trigger, deferred_reason=reason)" in traced
    assert b"emit_result(account_id, trigger, result, error=error)" in traced
    cls=next(n for n in ast.parse(traced).body if isinstance(n,ast.ClassDef) and n.name=="MonitorEngine")
    method=next(n for n in cls.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_xhs_dm_loop")
    ns={"asyncio":asyncio}
    exec(compile(ast.Module(body=[method],type_ignores=[]),"<dm-loop>","exec"),ns)
    async def independent():
        entered=asyncio.Event()
        async def process():
            entered.set()
        obj=SimpleNamespace(_running=True,_process_xhs_dm_automation=process)
        task=asyncio.create_task(ns["_xhs_dm_loop"](obj))
        await asyncio.wait_for(entered.wait(),2)
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        assert task.cancelled()
    asyncio.run(independent())
    assert b"await self._process_xhs_dm_automation()" in monitor
    assert monitor.count(b"await self._process_xhs_dm_automation()")==1
    from mediahub.douyin_realtime_patch import PATH as DOUYIN_PATH,transform as transform_douyin,WS_PATH,transform_ws,EDITS,SHA
    from mediahub.source_patch import transform_staged
    ws_raw=(root/WS_PATH).read_bytes()
    ws_fixed,ws_status=transform_ws(ws_raw)
    assert ws_status=="applied"
    assert b'notify_status("connected")' in ws_fixed
    assert b'notify_status("reconnecting")' in ws_fixed
    assert transform_ws(ws_fixed)==(None,"already_fixed")
    from mediahub.douyin_realtime_patch import WS_EDITS,WS_SHA
    previous_ws,_=transform_staged(ws_raw,WS_SHA,(WS_EDITS,),WS_PATH)
    assert transform_ws(previous_ws)==(ws_fixed,"applied")
    assert b'"sender_sec_uid": _s(_first(m, 14, b""))' in ws_fixed
    assert transform_ws(ws_raw+b"\n# unknown edit")== (None,"skipped_unrecognized_source")
    raw=(root/DOUYIN_PATH).read_bytes()
    repaired,state=transform_douyin(raw)
    assert state=="applied"
    assert transform_douyin(repaired)==(None,"already_fixed")
    assert transform_douyin(raw+b"\n# local edit\n")== (None,"skipped_unrecognized_source")
    assert transform_douyin(raw.replace(b"\n",b"\r\n"))==(repaired.replace(b"\n",b"\r\n"),"applied")
    cls=next(n for n in ast.parse(repaired).body if isinstance(n,ast.ClassDef) and n.name=="ImReceiverManager")
    method=next(n for n in cls.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_run")
    ns={"asyncio":asyncio}
    exec(compile(ast.Module(body=[method],type_ignores=[]),"<receiver>","exec"),ns)
    async def stopped():
        signals=[]
        async def run(account):
            return None
        obj=SimpleNamespace(_run_douyin=run,_accts={1:{"task":asyncio.current_task(),"queues":{object()}}},
            publish=lambda account,event:signals.append((account,event)))
        await ns["_run"](obj,1)
        assert signals==[(1,{"type":"receiver_stopped","account_id":1})]
        obj._accts[1]["queues"].clear()
        await ns["_run"](obj,1)
        assert len(signals)==1
    asyncio.run(stopped())
    assert b"verified_empty_incoming(m)" in repaired
    previous,previous_status=transform_staged(raw,SHA,(EDITS,),DOUYIN_PATH)
    assert previous_status=="applied"
    assert transform_douyin(previous)==(repaired,"applied")
    assert b'"type": "receiver_status"' in repaired
    assert b'st.pop("native_status", None)' in repaired
    assert b'state["native_status"] = status' in repaired
    assert b'q.put_nowait({"type": "receiver_status"' in repaired
    assert b"on_status=on_status" in repaired
    import tempfile
    from bootstrap import repair_dm_channels_reply,repair_dm_scope,repair_dm_history,repair_dm_channels,repair_dm_nickname,repair_mac_windowing,repair_dm_stream_limit
    target=root/"app/engine/action_jobs.py"
    with tempfile.TemporaryDirectory() as tmp:
        copy=Path(tmp)/"app/engine/action_jobs.py"
        copy.parent.mkdir(parents=True)
        original=target.read_bytes()
        copy.write_bytes(original)
        assert repair_dm_channels_reply(Path(tmp))=="applied"
        changed=copy.read_bytes()
        compile(changed,str(copy),"exec")
        assert b"await send_existing(self.browser, identity, account_id," in changed
        assert b"on_submit=lambda: self._mark_write_submit(AccountActionTask, task_id)" in changed
        asyncio.run(check_existing_reply(changed))
        assert repair_dm_channels_reply(Path(tmp))=="already_fixed"
        from mediahub.douyin_reply import EDITS as dm_edits
        released733=changed
        for before,after in reversed(dm_edits):
            assert released733.count(after.encode())==1
            released733=released733.replace(after.encode(),before.encode(),1)
        copy.write_bytes(released733)
        assert repair_dm_channels_reply(Path(tmp))=="applied" and copy.read_bytes()==changed
        copy.write_bytes(original+b"\n# modified\n")
        assert repair_dm_channels_reply(Path(tmp))=="skipped_unrecognized_source"
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        for relative,repairs in (("app/api/messages.py",(repair_dm_scope,repair_dm_history,repair_dm_channels,repair_dm_nickname,repair_dm_stream_limit)),
                                 ("app/windowing.py",(repair_mac_windowing,))):
            copy=base/relative
            copy.parent.mkdir(parents=True,exist_ok=True)
            copy.write_bytes((root/relative).read_bytes())
            for repair in repairs:
                expected="already_fixed" if repair is repair_dm_scope else "applied"
                assert repair(base)==expected,relative
            for repair in repairs:
                assert repair(base)=="already_fixed",relative
            compile(copy.read_bytes(),str(copy),"exec")
            if relative=="app/windowing.py":
                from unittest.mock import patch
                from mediahub import macos_windowing
                with patch.object(sys,"platform","darwin"), patch.object(macos_windowing,"foreground_pid",return_value=42), \
                        patch.object(macos_windowing,"restore_previous_app",return_value=True) as restore:
                    window={}
                    exec(compile(copy.read_bytes(),str(copy),"exec"),window)
                    classes=window["CHROMIUM_WINDOW_CLASSES"]
                    snapshot=window["capture_window_snapshot"](classes)
                    # CreatorHub 0.14.1 and the older MediaHub call forms.
                    assert window["send_window_to_back"](snapshot,classes,"title",0.45,target_pids={77})
                    restore.assert_called_once_with(42)
                    assert window["send_window_to_back"](snapshot,classes,"",0.4)
            if relative=="app/api/messages.py":
                source=copy.read_bytes()
                assert b"mediahub_channels: bool = False" in source
                assert b'platform == "shipinhao" and mediahub_channels' in source
                assert b"async def _execute_dm_sync()" in source
                assert b"mode = effective_mode" in source
                cls=ast.parse(source)
                register=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="_register_dm_stream")
                ns={"asyncio":asyncio,"_ACTIVE_DM_STREAMS":{},"_MAX_DM_STREAMS_PER_CLIENT":2}
                exec(compile(ast.Module(body=[register],type_ignores=[]),"<stream-limit>","exec"),ns)
                for key,count in (("127.0.0.1|MediaHub-Background-DM/1",3),("127.0.0.1|browser",2)):
                    events=[ns["_register_dm_stream"](key,i) for i in (2,4,6)]
                    assert sum(not e.is_set() for e in events)==count
                    fourth=ns["_register_dm_stream"](key,8)
                    assert not fourth.is_set()
                    assert events[0].is_set()
    from mediahub.interaction_probe import PATH as PROBE_PATH,transform as transform_probe
    raw=(root/PROBE_PATH).read_bytes()
    patched,status=transform_probe(raw)
    assert status=="applied"
    from mediahub.interaction_probe import SHA,EDITS,RESIDENT_EDITS
    from mediahub.source_patch import transform_staged
    previous,_=transform_staged(raw,SHA,(EDITS,RESIDENT_EDITS),PROBE_PATH)
    assert transform_probe(previous)==(patched,"applied")
    from mediahub.xhs_window import WINDOW_EDITS
    released731,_=transform_staged(raw,SHA,(EDITS,RESIDENT_EDITS,WINDOW_EDITS),PROBE_PATH)
    assert transform_probe(released731)==(patched,"applied")
    assert b'await self._visible_task_page(identity, background=not foreground)' in patched
    assert b'page = await background_task_tab(self, identity, ctx)' in patched
    assert b'quiet_xhs = await minimize(self, identity, context, page)' in patched
    assert b'if not foreground and not is_adspower and not quiet_xhs:' in patched
    assert b'await page.bring_to_front()' in patched
    assert patched.count(b"attach(ctx, identity)")==2
    assert b"detach(self._contexts[old_key])" in patched
    assert transform_probe(patched)==(None,"already_fixed")
    assert transform_probe(raw+b"\n# unknown modification")==(None,"skipped_unrecognized_source")
    print("Native XHS, message API, macOS and video-channel compatibility verified")


if __name__=="__main__":
    main(Path(sys.argv[1]))
