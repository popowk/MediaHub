import tempfile
import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch

from mediahub.inbox_realtime import InboxRealtime,MAX_STREAMS


class InboxRealtimeTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"notifications.sqlite"
        self.wb=SimpleNamespace(upstream_port=12345,source=Path(tmp.name)/"upstream.sqlite",
                                stop_event=threading.Event(),upstream_status=Mock(),logger=Mock())
        self.wb.upstream_status.status.return_value={"ready":True}

    def test_local_shutdown_during_headers_is_not_a_remote_failure(self):
        from http.client import RemoteDisconnected
        for cancel in (True,False):
            service=InboxRealtime(self.path)
            stop=threading.Event()
            def fail():
                if cancel:
                    stop.set()
                raise RemoteDisconnected()
            with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connect, \
                 patch("mediahub.inbox_realtime.record",return_value={}) as record:
                connect.return_value.getresponse.side_effect=fail
                service.run(self.wb,1,stop)
                self.assertEqual(record.call_count,int(not cancel))
                self.assertEqual(1 in service.next_due,not cancel)

    def test_settings_persist_and_disabled_stops_worker(self):
        task=InboxRealtime(self.path)
        self.assertFalse(task.public()["enabled"])
        task.configure(True)
        self.assertTrue(InboxRealtime(self.path).public()["enabled"])
        stop=threading.Event()
        task.workers[1]=(stop,Mock())
        transport=Mock()
        task.stream_sockets[1]=(stop,transport)
        task.configure(False)
        self.assertTrue(stop.is_set())
        import socket
        transport.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        self.assertFalse(InboxRealtime(self.path).public()["enabled"])
        with self.assertRaises(ValueError):
            task.configure("true")

    def test_ready_is_not_message_and_body_never_retained(self):
        wake=Mock()
        task=InboxRealtime(self.path,on_message=wake)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream; charset=utf-8"
            response.readline.side_effect=[b"event: ready\n",b"data: {}\n",b"\n",
                b": keepalive\n",b"\n",b"data: private-message\n",b"\n",b""]
            with patch.object(task,"set_state",wraps=task.set_state) as states:
                task.run(self.wb,1,threading.Event())
                self.assertEqual([c.args[1] for c in states.call_args_list],
                                 ["connecting","subscribed","receiving","fallback"])
            details=[json.loads(call.args[1]) for call in self.wb.logger.info.call_args_list
                     if call.args and call.args[0]=="detail %s"]
            self.assertTrue(any(d.get("task")=="dm_realtime" and d.get("stage")=="dispatch" for d in details))
            self.assertTrue(any(d.get("task")=="dm_realtime" and d.get("state")=="subscribed" for d in details))
            final=next(d for d in details if d.get("task")=="dm_realtime" and d.get("state")=="fallback")
            self.assertEqual(final["events"],1)
            self.assertEqual(final["exit_reason"],"eof")
            self.assertIn("elapsed_ms",final)
            self.assertNotIn("private-message",json.dumps(details))
            wake.assert_called_once_with()
            self.assertNotIn("private-message",str(task.public()))
            self.assertIn("last_event",task.public()["accounts"][0])
            connection.return_value.close.assert_called_once()
            response.close.assert_called_once()
            self.assertFalse(task.stream_sockets)
            self.assertEqual(connection.return_value.request.call_args.args[:2],
                             ("GET","/api/dm/stream?account_id=1"))

    def test_detached_response_transport_is_shutdown_and_released(self):
        task=InboxRealtime(self.path)
        task.configure(True)
        stop=threading.Event()
        task.workers[1]=(stop,Mock())
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            conn=connection.return_value
            transport=conn.sock
            response=conn.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            def headers():
                conn.sock=None
                return response
            conn.getresponse.side_effect=headers
            def blocked_read(*args):
                task.configure(False)
                raise OSError("interrupted")
            response.readline.side_effect=blocked_read
            task.run(self.wb,1,stop)
            self.assertTrue(stop.is_set())
            transport.shutdown.assert_called_once()
            response.close.assert_called_once()
            conn.close.assert_called_once()
            self.assertFalse(task.stream_sockets)

    def test_account_limit_and_disabled_tick(self):
        task=InboxRealtime(self.path)
        accounts=[{"id":i,"platform":"douyin","status":"active"} for i in range(1,8)]
        accounts.insert(0,{"id":99,"platform":"douyin","status":"invalid"})
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts) as directory,patch("mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            directory.assert_not_called()
            task.configure(True)
            task.tick(self.wb)
            self.assertEqual(worker.call_count,MAX_STREAMS)
            self.assertNotIn(99,task.workers)
            self.assertEqual(len(task.workers),MAX_STREAMS)
            directory.assert_called_once_with(self.wb.source,"douyin")

    def test_xhs_native_realtime_configuration_preserves_auto_reply_and_risk(self):
        from mediahub.inbox_realtime import configure_xhs_realtime, xhs_realtime_status
        values={"xhs_dm_monitor_enabled":True,"xhs_dm_realtime_enabled":True,
                "xhs_dm_auto_reply_enabled":False}
        with patch("mediahub.inbox_realtime.catalog.call") as call,patch(
                "mediahub.inbox_realtime.catalog.accounts",return_value=[{"id":1,"platform":"xhs"}]):
            call.return_value={"values":values}
            self.assertEqual(configure_xhs_realtime(self.wb,True),{"enabled":True})
            call.assert_called_once_with(self.wb.upstream_port,"/api/settings/engine",
                {"xhs_dm_monitor_enabled":True,"xhs_dm_realtime_enabled":True},method="PUT")
            call.reset_mock()
            call.side_effect=[{"values":values},{"realtime":{"state":"connected","connected":True,
                              "url":"private-socket-url","last_push_at":"private"}}]
            status=xhs_realtime_status(self.wb,1)
            self.assertTrue(status["enabled"])
            self.assertTrue(status["account"]["connected"])
            self.assertFalse(status["auto_reply_enabled"])
            self.assertNotIn("private",str(status))
            with self.assertRaises(ValueError):
                configure_xhs_realtime(self.wb,"true")

    def test_xhs_realtime_timestamps_are_utc_and_do_not_expose_raw_data(self):
        from mediahub.inbox_realtime import xhs_realtime_status
        values={"xhs_dm_monitor_enabled":True,"xhs_dm_realtime_enabled":True}
        data={"realtime":{"connected":True,"state":"connected",
                          "last_push_at":"2026-01-01T00:00:00",
                          "url":"private-url"},
              "last_push_at":"2026-01-01T08:00:02+08:00",
              "last_poll_at":"2026-01-01T00:00:03Z",
              "last_error":"private-error"}
        with patch("mediahub.inbox_realtime.catalog.call",side_effect=[{"values":values},data]),patch(
                "mediahub.inbox_realtime.catalog.accounts",return_value=[{"id":1,"platform":"xhs"}]),patch(
                "mediahub.inbox_realtime.time.time",return_value=1767225700):
            status=xhs_realtime_status(self.wb,1)
            self.assertEqual(status["account"]["last_event"],1767225600)
            self.assertEqual(status["account"]["last_push_read"],1767225602)
            self.assertEqual(status["account"]["last_poll"],1767225603)
            self.assertNotIn("private",str(status))

    def test_superseded_stream_does_not_count_as_message(self):
        wake=Mock()
        task=InboxRealtime(self.path,on_message=wake)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            response.readline.side_effect=[b"event: superseded\n",b"data: {}\n",b"\n"]
            task.run(self.wb,1,threading.Event())
            self.assertEqual(task.public()["accounts"][0]["state"],"fallback")
            self.assertNotIn("last_event",task.public()["accounts"][0])
            self.assertEqual(response.readline.call_count,3)
            wake.assert_not_called()


    def test_cancelled_worker_does_not_subscribe_or_process_last_event(self):
        task=InboxRealtime(self.path)
        stop=threading.Event()
        stop.set()
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            task.run(self.wb,1,stop)
            connection.assert_not_called()
            stop.clear()
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            def cancel_on_read():
                stop.set()
                return b"\n"
            # Trigger cancellation when the blank event separator arrives.
            def read(*args):
                if response.readline.call_count==1:
                    return b"data: private-message\n"
                return cancel_on_read()
            response.readline.side_effect=read
            task.run(self.wb,1,stop)
            self.assertEqual(response.readline.call_count,2)
            self.assertEqual(task.public()["accounts"],[])
            self.assertNotIn(1,task.next_due)
            connection.return_value.close.assert_called_once()

    def test_shutdown_interrupts_transport_without_disabling_saved_setting(self):
        import socket
        task=InboxRealtime(self.path)
        task.configure(True)
        stop=threading.Event()
        task.workers[1]=(stop,Mock())
        transport,peer=socket.socketpair()
        with transport,peer:
            peer.settimeout(1)
            task.stream_sockets[1]=(stop,transport)
            task.shutdown()
            task.shutdown()
            self.assertTrue(stop.is_set())
            self.assertEqual(peer.recv(1),b"")
        self.assertTrue(InboxRealtime(self.path).public()["enabled"])
        self.assertTrue(task.public()["enabled"])
        with patch("mediahub.inbox_realtime.catalog.accounts") as directory,patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            directory.assert_not_called()
            worker.assert_not_called()

    def test_shutdown_during_account_lookup_cannot_start_new_streams(self):
        task=InboxRealtime(self.path)
        task.configure(True)
        def accounts(*args):
            task.shutdown()
            return [{"id":1,"status":"active"}]
        with patch("mediahub.inbox_realtime.catalog.accounts",side_effect=accounts),patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            worker.assert_not_called()
        self.assertFalse(task.workers)
        self.assertTrue(InboxRealtime(self.path).public()["enabled"])

    def test_local_cancellation_does_not_create_failure_backoff(self):
        task=InboxRealtime(self.path)
        task.configure(True)
        stop=threading.Event()
        worker=Mock()
        worker.is_alive.return_value=False
        task.workers[1]=(stop,worker)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            def cancel(*args):
                task.configure(False)
                task.configure(True)
                return b""
            response.readline.side_effect=cancel
            task.run(self.wb,1,stop)
        self.assertNotIn(1,task.next_due)
        self.assertNotIn(1,task.states)
        accounts=[{"id":1,"status":"active"}]
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts),patch(
                "mediahub.inbox_realtime.threading.Thread") as replacement:
            task.tick(self.wb)
            replacement.assert_called_once()
            self.assertFalse(task.workers[1][0].is_set())

    def test_upstream_failure_keeps_backoff_even_after_repeated_enable(self):
        task=InboxRealtime(self.path)
        task.configure(True)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            connection.return_value.request.side_effect=OSError("unavailable")
            task.run(self.wb,1,threading.Event())
        import time
        self.assertGreater(task.next_due[1],time.monotonic()+250)
        deadline=task.next_due[1]
        with patch.object(task,"connect",side_effect=AssertionError("redundant DB write")):
            task.configure(True)
        self.assertEqual(task.next_due[1],deadline)
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=[{"id":1,"status":"active"}]),patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            worker.assert_not_called()

    def test_unavailable_inventory_preserves_real_failure_cooldown(self):
        task=InboxRealtime(self.path)
        task.configure(True)
        task.set_state(1,"fallback")
        task.next_due[1]=400
        task.set_state(2,"fallback")
        task.next_due[2]=90
        self.wb.upstream_status.status.return_value={"ready":False}
        with patch("mediahub.inbox_realtime.time.monotonic",return_value=100),patch(
                "mediahub.inbox_realtime.catalog.accounts") as directory,patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            directory.assert_not_called()
            worker.assert_not_called()
            self.assertEqual(task.next_due,{1:400})
            self.assertNotIn(2,task.states)
            self.wb.upstream_status.status.return_value={"ready":True}
            directory.return_value=[{"id":1,"status":"active"}]
            task.tick(self.wb)
            worker.assert_not_called()
            self.assertEqual(task.next_due[1],400)
            task.configure(False)
            task.tick(self.wb)
            task.configure(True)
            task.tick(self.wb)
            worker.assert_not_called()
            self.assertEqual(task.next_due[1],400)
        with patch("mediahub.inbox_realtime.time.monotonic",return_value=401),patch(
                "mediahub.inbox_realtime.catalog.accounts",return_value=[{"id":1,"status":"active"}]),patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            worker.assert_called_once()

    def test_confirmed_removed_account_drops_cooldown(self):
        task=InboxRealtime(self.path)
        task.configure(True)
        task.set_state(1,"fallback")
        task.next_due[1]=400
        with patch("mediahub.inbox_realtime.time.monotonic",return_value=100),patch(
                "mediahub.inbox_realtime.catalog.accounts",return_value=[]):
            task.tick(self.wb)
        self.assertEqual(task.next_due,{})
        self.assertEqual(task.public()["accounts"],[])

    def test_native_receiver_stopped_is_not_a_message_and_releases_stream(self):
        wake=Mock()
        task=InboxRealtime(self.path,on_message=wake)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            response.readline.side_effect=[b'data: {"type":"receiver_stopped","account_id":1}\n',b"\n"]
            task.run(self.wb,1,threading.Event())
            wake.assert_not_called()
            self.assertNotIn("last_event",task.public()["accounts"][0])
            self.assertEqual(task.public()["accounts"][0]["state"],"fallback")
            self.assertGreater(task.next_due[1],__import__("time").monotonic()+250)
            response.close.assert_called_once()
            connection.return_value.close.assert_called_once()

    def test_verified_empty_incoming_rejects_ambiguous_and_control_frames(self):
        from mediahub.douyin_realtime_patch import verified_empty_incoming
        msg={"msg_type":99,"is_self":False,"sender_uid":"123456","peer_uid":"123456",
             "conv_id":"0:1:123456:654321","server_msg_id":"123","create_time":12345}
        self.assertTrue(verified_empty_incoming(msg))
        for changes in ({"msg_type":50001},{"msg_type":0},{"is_self":True},
                        {"is_self":None},{"sender_uid":""},{"peer_uid":"654321"},
                        {"server_msg_id":""},{"server_msg_id":"last:c"},
                        {"server_msg_id":"ws:123"},{"conv_id":"unverified"},
                        {"create_time":0}):
            with self.subTest(changes=changes):
                self.assertFalse(verified_empty_incoming({**msg,**changes}))

    def test_notification_routes_prioritize_covered_accounts_without_eviction(self):
        routes={"a":{"platform":"douyin","account":"4"},
                "b":{"platform":"","account":"3"},
                "xhs":{"platform":"xhs","account":""}}
        task=InboxRealtime(self.path,notification_routes=lambda:routes)
        task.configure(True)
        accounts=[{"id":i,"status":"active"} for i in range(1,6)]
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts),patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            worker.return_value.is_alive.return_value=True
            task.tick(self.wb)
            self.assertEqual(set(task.workers),{1,3,4})
            status=task.public()
            self.assertEqual((status["eligible_count"],status["allocated_count"]),(5,3))
            self.assertEqual({a["account_id"] for a in status["accounts"] if a["notification_priority"]},{3,4})
            self.assertEqual({a["account_id"] for a in status["accounts"] if not a["allocated"]},{2,5})
            routes.clear()
            routes["new"]={"platform":"douyin","account":"1"}
            task.tick(self.wb)
            self.assertEqual(set(task.workers),{1,3,4})
            self.assertFalse(any(stop.is_set() for stop,_ in task.workers.values()))
            worker.assert_called()

    def test_global_routes_rotate_due_accounts_without_bypassing_cooldown(self):
        task=InboxRealtime(self.path,notification_routes=lambda:{"all":{"platform":"","account":""}})
        task.configure(True)
        accounts=[{"id":i,"status":"active"} for i in range(1,5)]
        task.next_due.update({1:120,2:90,3:0,4:10})
        with patch("mediahub.inbox_realtime.catalog.accounts",return_value=accounts),patch(
                "mediahub.inbox_realtime.time.monotonic",return_value=100),patch(
                "mediahub.inbox_realtime.threading.Thread") as worker:
            task.tick(self.wb)
            self.assertEqual(set(task.workers),{2,3,4})
            self.assertEqual(worker.call_count,MAX_STREAMS)
            self.assertEqual(task.next_due[1],120)
            self.assertTrue(all(a["notification_priority"] for a in task.public()["accounts"]))


    def test_healthy_subscription_survives_old_renewal_deadline(self):
        from mediahub.inbox_realtime import RENEW_SECONDS
        task=InboxRealtime(self.path,on_message=Mock())
        clock=[100.0]
        with patch("mediahub.inbox_realtime.time.monotonic",side_effect=lambda:clock[0]),patch(
                "mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            lines=iter([b": keepalive\n",b"data: message\n",b"\n",b""])
            def read(*_):
                clock[0]+=RENEW_SECONDS+1
                return next(lines)
            response.readline.side_effect=read
            task.run(self.wb,1,threading.Event())
            task.on_message.assert_called_once()
            self.assertIn("last_heartbeat",task.public()["accounts"][0])
            self.assertEqual(response.readline.call_count,4)

    def test_rotation_only_for_due_waiting_account(self):
        from mediahub.inbox_realtime import RENEW_SECONDS
        task=InboxRealtime(self.path)
        task.eligible_ids=(1,2,3,4)
        task.workers={i:(threading.Event(),Mock()) for i in (1,2,3)}
        task.wait_since={4:100}
        with patch("mediahub.inbox_realtime.time.monotonic",return_value=100+RENEW_SECONDS):
            self.assertTrue(task.rotation_needed(1,100))
            task.next_due[4]=100+RENEW_SECONDS+60
            self.assertFalse(task.rotation_needed(1,100))
            task.next_due.clear()
            task.wait_since.clear()
            self.assertFalse(task.rotation_needed(1,100))

    def test_only_one_healthy_stream_rotates_for_waiting_account(self):
        from mediahub.inbox_realtime import RENEW_SECONDS
        task=InboxRealtime(self.path)
        task.eligible_ids=(1,2,3,4)
        task.workers={i:(threading.Event(),Mock()) for i in (1,2,3)}
        task.wait_since={4:100}
        with patch("mediahub.inbox_realtime.time.monotonic",return_value=100+RENEW_SECONDS):
            self.assertTrue(task.rotation_needed(1,100))
            self.assertFalse(task.rotation_needed(2,100))
            task.rotating.clear()
            del task.workers[1]
            self.assertFalse(task.rotation_needed(2,100))

    def test_unexpected_stream_exception_is_logged_with_correlated_stack_trace(self):
        task=InboxRealtime(self.path)
        with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="text/event-stream"
            response.readline.side_effect=RuntimeError("private SSE body")
            task.run(self.wb,1,threading.Event())
        details=[json.loads(call.args[1]) for call in self.wb.logger.info.call_args_list
                 if call.args and call.args[0]=="detail %s"]
        failed=next(d for d in details if d.get("task")=="dm_realtime" and d.get("stage")=="failed")
        self.assertEqual((failed["platform"],failed["account_id"],failed["state"]),
                         ("douyin",1,"uncertain"))
        self.assertRegex(failed["incident"],r"^[a-f0-9]{12}$")
        failures=[json.loads(call.args[1]) for call in self.wb.logger.error.call_args_list
                  if call.args and call.args[0]=="failure %s"]
        self.assertTrue(failures[0]["stack"])
        self.assertEqual(failures[0]["incident"],failed["incident"])
        self.assertNotIn("private SSE body",json.dumps(details+failures))
        final=next(d for d in reversed(details) if d.get("task")=="dm_realtime" and d.get("stage")=="finished")
        self.assertEqual(final["state"],"uncertain")
        self.assertEqual(final["exit_reason"],"exception")
        self.assertIn("elapsed_ms",final)

# Native transport status is separate from local SSE heartbeats and message events.
class NativeStatusTest(unittest.TestCase):
    def test_native_connection_frames_do_not_wake_message_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=InboxRealtime(Path(tmp)/"state.db",on_message=Mock())
            wb=Mock();wb.stop_event.is_set.return_value=False;wb.upstream_port=12345
            with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection:
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.getheader.return_value="text/event-stream"
                response.readline.side_effect=[b': keepalive\n',b'\n',
                    b'data: {"type":"receiver_status","account_id":99,"status":"connected"}\n',b'\n',
                    b'data: {"type":"receiver_stopped","account_id":99}\n',b'\n',
                    b'data: {"type":"receiver_status","account_id":1,"status":"invalid"}\n',b'\n',
                    b'data: {"type":"receiver_status","account_id":1,"status":"connected"}\n',b'\n',
                    b'data: {"type":"receiver_status","account_id":1,"status":"reconnecting"}\n',b'\n',b'']
                task.run(wb,1,threading.Event())
                task.on_message.assert_not_called()
                details=[json.loads(call.args[1]) for call in wb.logger.info.call_args_list if call.args[0]=="detail %s"]
                self.assertEqual([x["native_status"] for x in details if x.get("state")=="subscribed" and "native_status" in x],["connected","reconnecting"])
                self.assertEqual(details[-1]["events"],0)
                self.assertEqual(details[-1]["heartbeats"],1)
                self.assertEqual(details[-1]["exit_reason"],"eof")

class ThreeDouyinStreamsTest(unittest.TestCase):
    def test_three_active_accounts_keep_all_slots_without_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=InboxRealtime(Path(tmp)/"state.db")
            task.eligible_ids=(2,4,6)
            task.workers={i:(threading.Event(),Mock()) for i in (2,4,6)}
            with patch("mediahub.inbox_realtime.time.monotonic",return_value=10000):
                self.assertFalse(any(task.rotation_needed(i,0) for i in (2,4,6)))

    def test_expected_rotation_is_waiting_not_transport_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=InboxRealtime(Path(tmp)/"state.db")
            wb=Mock();wb.stop_event.is_set.return_value=False;wb.upstream_port=12345
            with patch("mediahub.inbox_realtime.http.client.HTTPConnection") as connection,patch.object(task,"rotation_needed",return_value=True):
                response=connection.return_value.getresponse.return_value
                response.status=200
                response.getheader.return_value="text/event-stream"
                task.run(wb,1,threading.Event())
            self.assertEqual(task.states[1]["state"],"waiting")
            self.assertEqual(task.states[1]["native_status"],"unknown")
            details=[json.loads(call.args[1]) for call in wb.logger.info.call_args_list if call.args[0]=="detail %s"]
            self.assertEqual((details[-1]["state"],details[-1]["exit_reason"]),("waiting","rotation"))


class ContactHydrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_lookup_is_coalesced_and_excludes_outbound_and_wrong_sender(self):
        import time
        from unittest.mock import AsyncMock
        from mediahub.douyin_realtime_patch import schedule_contact
        state={"queues":{object()}}
        receiver=SimpleNamespace(_accts={1:state})
        incoming=dict(msg_type=1,is_self=False,create_time=int(time.time()),sender_uid="456789",
                      peer_uid="456789",server_msg_id="100",conv_id="0:1:123456:456789")
        with patch("mediahub.douyin_realtime_patch._fill_contacts",new_callable=AsyncMock) as hydrate:
            for change in (dict(is_self=True),dict(sender_uid="123456"),dict(create_time=1)):
                schedule_contact(receiver,1,dict(incoming,**change))
            self.assertNotIn("contact_pending",state)
            schedule_contact(receiver,1,incoming)
            schedule_contact(receiver,1,incoming)
            self.assertEqual(state["contact_pending"],{incoming["conv_id"]:"456789"})
            await state["contact_task"]
            hydrate.assert_awaited_once()
            self.assertFalse(state["contact_pending"])

    async def test_message_during_contact_lookup_survives_and_has_its_own_profile(self):
        import asyncio,time
        from mediahub.douyin_realtime_patch import schedule_contact
        state={"contact_due":asyncio.get_running_loop().time()+60}
        receiver=SimpleNamespace(_accts={1:state})
        def push(peer):
            schedule_contact(receiver,1,dict(msg_type=1,is_self=False,create_time=int(time.time()),
                sender_uid=peer,peer_uid=peer,server_msg_id="100",conv_id="0:1:123456:"+peer,
                sender_sec_uid="MS4w"+peer,conv_short_id="999"))
        received=[]
        async def hydrate(receiver,account,st,batch,info):
            received.append((batch,info))
            if len(received)==1:
                push("234567")
        with patch("mediahub.douyin_realtime_patch._fill_contacts",side_effect=hydrate):
            push("123458")
            await state["contact_task"]
        self.assertEqual([next(iter(b.values())) for b,d in received],["123458","234567"])
        from mediahub.dm_queue import message_identity
        conv="0:1:123456:234567"
        trace=message_identity(dict(platform="douyin",account_id=1,conv_id=conv,msg_id="100"))[:16]
        self.assertEqual(received[1][1][conv],("MS4w234567","999",trace))

    async def test_guarded_snapshot_is_only_written_for_current_own_peer(self):
        from contextlib import nullcontext
        from unittest.mock import AsyncMock
        from mediahub.douyin_realtime_patch import _fill_contacts,relay_contact_trace
        conv="0:1:123456:456789"
        row=dict(conv_id=conv,peer_uid="456789",peer_nickname="新客户",raw_json='{"self_uid":"123456"}')
        acc=SimpleNamespace(platform="douyin",uid="123456",status="active",login_revision=8,
                            storage_state="fixture",proxy="")
        session=Mock()
        session.exec.return_value.one_or_none.return_value=None
        conversation=Mock(side_effect=lambda **fields:SimpleNamespace(**fields))
        client=Mock(last_error="",fetch_dm_conversations=AsyncMock(return_value=[row,dict(row,conv_id="other")]))
        client.session_scope.return_value=nullcontext()
        async def guarded(account,kind,label,callback,empty_result):
            self.assertEqual((account,label),(1,"dm:1"))
            self.assertIn(kind,("light","heavy"))
            return await callback()
        engine=SimpleNamespace(guarded_read_pair=AsyncMock(side_effect=guarded))
        runtime=SimpleNamespace(engine=engine,cfg=object())
        modules={"app":SimpleNamespace(runtime=runtime),"app.db":SimpleNamespace(get_session=lambda:nullcontext(session)),
                 "app.models":SimpleNamespace(DmConversation=conversation,DouyinAccount=object),
                 "app.platforms.douyin":SimpleNamespace(DouyinClient=Mock(return_value=client),cookie_from_state=lambda _:True),
                 "app.risk":SimpleNamespace(OperationKind=SimpleNamespace(READ_HEAVY="heavy",READ_LIGHT="light")),
                 "app.transport_matrix":SimpleNamespace(resolve_transport=lambda *a:{"effective_mode":"api"},
                                                        douyin_client_environment=lambda _:{}),
                 "app.services":SimpleNamespace(account_profiles=Mock()),"sqlmodel":SimpleNamespace(select=Mock())}
        with patch.dict("sys.modules",modules):
            for revision in (8,9):
                state={"contact_pending":{conv:"456789"}}
                session.get.side_effect=[acc,SimpleNamespace(platform="douyin",uid="123456",status="active",login_revision=revision)]
                session.add.reset_mock()
                await _fill_contacts(SimpleNamespace(_accts={1:state}),1,state)
                if revision==8:
                    session.add.assert_called_once()
                    self.assertEqual(session.add.call_args.args[0].peer_nickname,"新客户")
                else:
                    session.add.assert_not_called()
            # A first inbound push can precede the platform conversation list.
            modules["app.models"].DmMessage=Mock()
            latest=SimpleNamespace(direction="in",text="fixture text",create_time=1234)
            session.exec.return_value.first.return_value=latest
            sec="MS4wLjABAAAAfixture"
            client.fetch_im_user_profiles=AsyncMock(return_value={
                sec:dict(sec_uid=sec,nickname="客户乙"),"other":dict(sec_uid="other",nickname="他人")})
            client.fetch_dm_conversations.reset_mock()
            for revision,expected in ((8,True),(9,False)):
                state={"contact_due":1e20}
                session.get.side_effect=[acc,SimpleNamespace(platform="douyin",uid="123456",status="active",login_revision=revision)]
                session.add.reset_mock()
                from mediahub.dm_queue import message_identity
                trace=message_identity(dict(platform="douyin",account_id=1,conv_id=conv,msg_id="100"))[:16]
                with patch("builtins.print") as stream:
                    await _fill_contacts(SimpleNamespace(_accts={1:state}),1,state,{conv:"456789"},{conv:(sec,"999",trace)})
                phases=[]
                logger=Mock()
                for call in stream.call_args_list:
                    line=call.args[0]
                    self.assertTrue(relay_contact_trace(logger,line))
                    event=json.loads(logger.info.call_args.args[1])
                    phase=[k for k in event if k.startswith("nickname_") and k.endswith("_ms")]
                    self.assertEqual(len(phase),1)
                    phases.extend(phase)
                    self.assertEqual(event["nickname_trace"],trace)
                    self.assertEqual(event["account_id"],1)
                    for private in ("客户乙",sec,conv,'"456789"',"fixture text"):
                        self.assertNotIn(private,line)
                self.assertEqual(phases,["nickname_read_ms","nickname_resolved_ms","nickname_committed_ms"] if expected else ["nickname_read_ms"])
                self.assertEqual(session.add.called,expected)
                if expected:
                    contact=session.add.call_args.args[0]
                    self.assertEqual((contact.peer_nickname,contact.peer_uid,contact.peer_sec_uid,contact.conv_short_id),
                                     ("客户乙","456789",sec,"999"))
                    self.assertEqual(contact.last_time,1234)
            client.fetch_im_user_profiles.assert_awaited_with([sec])
            client.fetch_dm_conversations.assert_not_awaited()
            self.assertEqual(engine.guarded_read_pair.await_args.args[1],"light")
            session.exec.return_value.one_or_none.return_value=SimpleNamespace(
                peer_uid="456789",peer_nickname="",peer_sec_uid="MS4wother")
            session.get.side_effect=[acc]
            client.fetch_im_user_profiles.reset_mock()
            await _fill_contacts(SimpleNamespace(_accts={1:state}),1,state,{conv:"456789"},{conv:(sec,"999")})
            client.fetch_im_user_profiles.assert_not_awaited()

            # Exercise both session reads against an existing SQLite row, then
            # reopen the database to verify what the guarded lookup committed.
            import sqlite3
            from contextlib import closing
            pending="抖音用户（尾号 6789，昵称待同步）"
            session.get.side_effect=None
            session.get.return_value=acc
            cases=(
                ("456789",sec,pending,sec,sec,True,"456789",sec,"客户乙"),
                ("456789","",pending,"","",True,"456789","","客户乙"),
                ("","","无凭据旧名","","",True,"","","无凭据旧名"),
                ("","",pending,sec,sec,True,"456789",sec,"客户乙"),
                ("","","无凭据旧名",sec,sec,True,"456789",sec,"客户乙"),
                ("",sec,"有凭据旧名",sec,sec,True,"456789",sec,"有凭据旧名"),
                ("456789",sec,"已核实",sec,sec,False,"456789",sec,"已核实"),
                ("999999",sec,pending,sec,sec,False,"999999",sec,pending),
                ("","MS4wOther",pending,sec,sec,False,"","MS4wOther",pending),
                ("",sec,pending,"","MS4wOther",True,"",sec,pending),
                ("",sec,pending,"",sec,True,"456789",sec,"客户乙"),
            )
            for old_uid,old_sec,old_name,sender_sec,returned_sec,reads,end_uid,end_sec,end_name in cases:
                with self.subTest(old_uid=old_uid,old_sec=old_sec,old_name=old_name,sender_sec=sender_sec,
                                  returned_sec=returned_sec),tempfile.TemporaryDirectory() as tmp:
                    source=Path(tmp)/"source.db"
                    with closing(sqlite3.connect(source)) as db,db:
                        db.execute("CREATE TABLE dmconversation(peer_uid TEXT,peer_sec_uid TEXT,peer_nickname TEXT)")
                        db.execute("INSERT INTO dmconversation VALUES(?,?,?)",(old_uid,old_sec,old_name))
                    def existing():
                        with closing(sqlite3.connect(source)) as db:
                            db.row_factory=sqlite3.Row
                            return SimpleNamespace(**dict(db.execute("SELECT * FROM dmconversation").fetchone()))
                    staged=[]
                    def commit():
                        with closing(sqlite3.connect(source)) as db,db:
                            for item in staged:
                                db.execute("UPDATE dmconversation SET peer_uid=?,peer_sec_uid=?,peer_nickname=?",
                                           (item.peer_uid,item.peer_sec_uid,item.peer_nickname))
                        staged.clear()
                    session.exec.return_value.one_or_none.side_effect=existing
                    session.add.side_effect=staged.append
                    session.commit.side_effect=commit
                    client.fetch_im_user_profiles=AsyncMock(return_value={
                        sec:dict(sec_uid=returned_sec,nickname="客户乙")})
                    client.fetch_dm_conversations=AsyncMock(return_value=[dict(row,peer_sec_uid=returned_sec,peer_nickname="客户乙")])
                    state={}
                    await _fill_contacts(SimpleNamespace(_accts={1:state}),1,state,{conv:"456789"},{conv:(sender_sec,"999")})
                    self.assertEqual(client.fetch_im_user_profiles.await_count,int(reads and bool(sender_sec)))
                    self.assertEqual(client.fetch_dm_conversations.await_count,int(reads and not sender_sec))
                    after=existing()
                    self.assertEqual((after.peer_uid,after.peer_sec_uid,after.peer_nickname),(end_uid,end_sec,end_name))

    def test_contact_trace_rejects_unrelated_or_unbounded_fields(self):
        from mediahub.douyin_realtime_patch import relay_contact_trace
        valid={"account_id":1,"nickname_trace":"ab12ab12ab12ab12","nickname_read_ms":123}
        logger=Mock()
        for invalid in (dict(valid,account_id=True),dict(valid,nickname_trace="user-123456"),
                        dict(valid,nickname_read_ms=-1),dict(valid,nickname_read_ms=True),
                        dict(valid,nickname_resolved_ms=126),dict(valid,body="private"),
                        {k:v for k,v in valid.items() if k!="nickname_trace"}):
            self.assertTrue(relay_contact_trace(logger,"[MediaHub Douyin contact] "+json.dumps(invalid)))
        self.assertTrue(relay_contact_trace(logger,"[MediaHub Douyin contact] "+"x"*300))
        self.assertTrue(relay_contact_trace(logger,"[MediaHub Douyin contact] invalid private body"))
        forwarded=[line for line in ("[MediaHub Douyin contact] raw private field","ordinary child output")
                   if not relay_contact_trace(logger,line)]
        self.assertEqual(forwarded,["ordinary child output"])
        logger.info.assert_not_called()

    async def test_optional_trace_failure_never_blocks_scheduled_contact(self):
        import time
        from unittest.mock import AsyncMock
        from mediahub.douyin_realtime_patch import schedule_contact
        conv="0:1:123456:456789"
        msg=dict(msg_type=1,is_self=False,create_time=int(time.time()),sender_uid="456789",
                 peer_uid="456789",conv_id=conv)
        for mid in ("","100"):
            state={"queues":{object()}}
            receiver=SimpleNamespace(_accts={1:state})
            with patch("mediahub.douyin_realtime_patch.verified_empty_incoming",return_value=True),patch(
                    "mediahub.dm_queue.message_identity",side_effect=ValueError("unavailable")),patch(
                    "mediahub.douyin_realtime_patch._fill_contacts",new_callable=AsyncMock) as hydrate:
                schedule_contact(receiver,1,dict(msg,server_msg_id=mid) if mid else msg)
                await state["contact_task"]
            self.assertEqual(hydrate.await_args.args[3:5],({conv:"456789"},{conv:("","","")}))
