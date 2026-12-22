"""Version-checked compatibility repair for native XHS push reception.

Observes first-party responses on the existing logged-in page. The guarded
push reader can revisit the native chat page on stale data; no direct platform
API calls, rate-limit changes, or changes to auto-reply settings.
"""
import asyncio
import time
from pathlib import Path
from .source_patch import source_file, replace_source, transform_staged

PATCHES = [
  [
    "app/engine/dm_automation.py",
    "62dc6e869eee0355a7f4469f82c84835be123320",
    [
      [
        "    fetch_history_in_page,\n",
        "    fetch_history_in_page,\n    _page_cache, _path, _safe_json, _CHATS_PATH, _UNREAD_PATH,\n"
      ],
      [
        "        self._observer_callbacks: dict[int, Any] = {}\n",
        "        self._observer_callbacks: dict[int, Any] = {}\n        self._response_callbacks: dict[int, Any] = {}\n        self._pending_wakes: dict[int, tuple[str, float]] = {}\n"
      ],
      [
        "    def _schedule_wake(self, account_id: int, reason: str, *, delay: float) -> None:\n        if self._wake_callback is None:\n            return\n        previous = self._wake_tasks.get(account_id)\n        if previous is not None and not previous.done():\n            if reason == \"push\":\n                previous.cancel()\n            else:\n                return\n        event_at = time.monotonic()\n\n        async def run() -> None:\n            try:\n                await asyncio.sleep(max(0.1, delay))\n                if reason == \"reconnect\" and bool(\n                        (self._realtime_status.get(account_id) or {}).get(\"connected\")):\n                    return\n                # A concurrent poll that completed after this frame already\n                # included the new frontier; avoid a duplicate HTTP read.\n                if reason == \"push\" and self._last_poll_monotonic.get(\n                        account_id, 0.0) >= event_at:\n                    return\n                await self._wake_callback(account_id, reason)\n            except asyncio.CancelledError:\n                pass\n            finally:\n                if self._wake_tasks.get(account_id) is asyncio.current_task():\n                    self._wake_tasks.pop(account_id, None)\n\n        self._wake_tasks[account_id] = asyncio.create_task(run())\n\n",
        "    def _schedule_wake(self, account_id: int, reason: str, *, delay: float) -> None:\n        if self._wake_callback is None or not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n            return\n        # A newer frame must not cancel an in-flight DB write or guarded read.\n        # Coalesce it into one trailing pass instead.\n        self._pending_wakes[account_id] = (reason, delay)\n        previous = self._wake_tasks.get(account_id)\n        if previous is not None and not previous.done():\n            return\n\n        async def run() -> None:\n            try:\n                while account_id in self._pending_wakes:\n                    why, wait = self._pending_wakes.pop(account_id)\n                    await asyncio.sleep(max(0.1, wait))\n                    if not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n                        break\n                    if why == \"reconnect\" and bool(\n                            (self._realtime_status.get(account_id) or {}).get(\"connected\")):\n                        continue\n                    await self._wake_callback(account_id, why)\n            except asyncio.CancelledError:\n                pass\n            finally:\n                if self._wake_tasks.get(account_id) is asyncio.current_task():\n                    self._wake_tasks.pop(account_id, None)\n                    self._pending_wakes.pop(account_id, None)\n\n        self._wake_tasks[account_id] = asyncio.create_task(run())\n\n"
      ],
      [
        "                def on_websocket(socket: Any) -> None:\n",
        "                old_response = self._response_callbacks.pop(account_id, None)\n                if previous is not None and old_response is not None:\n                    try:\n                        previous.remove_listener(\"response\", old_response)\n                    except Exception:\n                        pass\n\n                async def on_native_response(response: Any) -> None:\n                    # Observe the first-party signed reads continuously, including\n                    # responses that arrive before the debounced socket wake.\n                    if self._observer_pages.get(account_id) is not page or not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n                        return\n                    path = _path(response)\n                    if path not in (_CHATS_PATH, _UNREAD_PATH) or int(getattr(response, \"status\", 0) or 0) != 200:\n                        return\n                    body = await _safe_json(response)\n                    if self._observer_pages.get(account_id) is not page or not isinstance(body, dict) or body.get(\"success\") is False or str(body.get(\"code\", \"0\")) not in (\"0\", \"\"):\n                        return\n                    cache = _page_cache(page)\n                    if path == _UNREAD_PATH:\n                        cache[\"unread\"] = body\n                        return\n                    rows = (body.get(\"data\") or {}).get(\"chats\") if isinstance(body.get(\"data\"), dict) else None\n                    if not isinstance(rows, list):\n                        return\n                    frontier = {}\n                    for row in rows:\n                        if not isinstance(row, dict):\n                            continue\n                        ident = str(row.get(\"chat_id\") or row.get(\"conversation_id\") or row.get(\"chat_user_id\") or \"\")\n                        try:\n                            maximum = int(row.get(\"max_store_id\") or 0)\n                        except (ValueError, TypeError):\n                            continue\n                        if ident and maximum > 0:\n                            frontier[ident] = maximum\n                    old = cache.get(\"native_frontier\")\n                    cache[\"native_chats\"] = body\n                    cache[\"native_chats_at\"] = time.monotonic()\n                    cache[\"native_frontier\"] = {**(old or {}), **{k: max(v, (old or {}).get(k, 0)) for k, v in frontier.items()}}\n                    if old is not None and any(v > old.get(k, 0) for k, v in frontier.items()):\n                        self._schedule_wake(account_id, \"push\", delay=0.3)\n\n                def on_websocket(socket: Any) -> None:\n"
      ],
      [
        "                self._observer_callbacks[account_id] = on_websocket\n",
        "                self._observer_callbacks[account_id] = on_websocket\n                self._response_callbacks[account_id] = on_native_response\n                page.on(\"response\", on_native_response)\n"
      ],
      [
        "                    def on_frame(payload: Any) -> None:\n                        status[\"connected\"] = True",
        "                    def on_frame(payload: Any) -> None:\n                        if self._active_sockets.get(account_id) != socket_id or not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n                            return\n                        status[\"connected\"] = True"
      ],
      [
        "            observed_page = self._observer_pages.pop(account_id, None)\n",
        "            observed_page = self._observer_pages.pop(account_id, None)\n            response_cb = self._response_callbacks.pop(account_id, None)\n            if response_cb is not None and observed_page is not None:\n                try:\n                    observed_page.remove_listener(\"response\", response_cb)\n                except Exception:\n                    pass\n"
      ],
      [
        "        task = self._wake_tasks.pop(account_id, None)\n",
        "        self._pending_wakes.pop(account_id, None)\n        task = self._wake_tasks.pop(account_id, None)\n"
      ],
      [
        "        callback = self._observer_callbacks.pop(account_id, None)\n        if page is not None and callback is not None:\n",
        "        callback = self._observer_callbacks.pop(account_id, None)\n        response_cb = self._response_callbacks.pop(account_id, None)\n        if page is not None and response_cb is not None:\n            try:\n                page.remove_listener(\"response\", response_cb)\n            except Exception:\n                pass\n        if page is not None and callback is not None:\n"
      ],
      [
        "        self._wake_tasks.clear()\n",
        "        self._wake_tasks.clear()\n        self._pending_wakes.clear()\n"
      ],
      [
        "        self._observer_pages.clear()\n",
        "        for account_id, callback in self._response_callbacks.items():\n            page = self._observer_pages.get(account_id)\n            if page is not None:\n                try:\n                    page.remove_listener(\"response\", callback)\n                except Exception:\n                    pass\n        self._response_callbacks.clear()\n        self._observer_pages.clear()\n"
      ],
      [
        "                if hist_error:\n                    continue\n",
        "                if hist_error:\n                    continue\n                # A stale history response must never advance the frontier past\n                # a message not actually returned by the platform.\n                if max((int(msg.get(\"store_id\") or 0) for msg in parsed.get(\"messages\", [])), default=0) < new_max:\n                    continue\n"
      ],
      [
        "                    if global_baseline or new_max <= old_max:\n",
        "                    if global_baseline or new_max == old_max:\n"
      ],
      [
        "                    if old is None:\n                        old = DmConversation(\n",
        "                    if old is not None and old_max > new_max:\n                        # A DOM preview or stale response must not overwrite a newer conversation.\n                        continue\n                    if old is None:\n                        old = DmConversation(\n"
      ]
    ]
  ],
  [
    "app/browser/xhs_im.py",
    "23422588d033927085dd58e896873ee3d0af6c67",
    [
      [
        "import json\nimport weakref",
        "import json\nimport time\nimport weakref"
      ],
      [
        "        payloads = list(captured_chats)\n        if not payloads:\n",
        "        payloads = list(captured_chats)\n        if not payloads and time.monotonic() - cache.get(\"native_chats_at\", -1e9) <= 10:\n            native = cache.get(\"native_chats\")\n            if isinstance(native, dict):\n                payloads.append(native)\n        if not payloads:\n"
      ]
    ]
  ]
]


def transform(raw, original_sha, edits):
    return transform_staged(raw, original_sha, (edits,), "<xhs-realtime>")


# Incremental repair on top of the previous released patch, preserving upgrades.
UNREAD_EDITS = [["                    if path == _UNREAD_PATH:\n                        cache[\"unread\"] = body\n                        return\n","                    if path == _UNREAD_PATH:\n                        from mediahub.xhs_unread import unread_counts, apply_native_unread\n                        cache[\"unread\"] = body\n                        counts = unread_counts(body)\n                        previous = cache.get(\"native_unread_counts\", {})\n                        if counts and counts != previous:\n                            try:\n                                increased = apply_native_unread(account_id, counts, previous)\n                            except Exception:\n                                increased = any(v > previous.get(k, 0) for k, v in counts.items())\n                            else:\n                                cache[\"native_unread_counts\"] = {**previous, **counts}\n                            if increased:\n                                self._schedule_wake(account_id, \"push\", delay=0.3)\n                        return\n"]]


NICKNAME_EDITS = [["                    for field in (\n                        \"peer_uid\", \"peer_sec_uid\", \"peer_nickname\", \"peer_avatar\",", "                    from mediahub.contact_details import preserve_nickname\n                    item = dict(item)\n                    item[\"peer_nickname\"] = preserve_nickname(item, old)\n                    for field in (\n                        \"peer_uid\", \"peer_sec_uid\", \"peer_nickname\", \"peer_avatar\","]]


def transform_unread(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 2)


def transform_native(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 3)


IDENTITY_EDITS = {
  "app/engine/dm_automation.py": [
    [
      "        self._pending_wakes[account_id] = (reason, delay)\n        previous = self._wake_tasks.get(account_id)",
      "        pending = self._pending_wakes.get(account_id)\n        if pending is None or reason == \"push\" or pending[0] != \"push\":\n            self._pending_wakes[account_id] = (reason, delay)\n        previous = self._wake_tasks.get(account_id)"
    ],
    [
      "                def on_websocket(socket: Any) -> None:\n                    url = str(getattr(socket, \"url\", \"\") or \"\")",
      "                def on_websocket(socket: Any) -> None:\n                    if self._observer_pages.get(account_id) is not page or not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n                        return\n                    url = str(getattr(socket, \"url\", \"\") or \"\")"
    ],
    [
      "                    from mediahub.contact_details import preserve_nickname\n                    item = dict(item)\n                    item[\"peer_nickname\"] = preserve_nickname(item, old)",
      "                    from mediahub.contact_details import merge_verified_peer\n                    item = merge_verified_peer(item, old)"
    ],
    [
      "                        DmConversation.account_id == account_id,\n                        DmConversation.conv_id == conv_id,",
      "                        DmConversation.account_id == account_id,\n                        DmConversation.platform == \"xhs\",\n                        DmConversation.conv_id == conv_id,"
    ],
    [
      "                        row.direction = str(msg.get(\"direction\") or \"in\")",
      "                        row.direction = str(msg.get(\"direction\") or \"unknown\")"
    ]
  ],
  "app/browser/xhs_im.py": [
    [
      "            \"peer_nickname\": str(info.get(\"nickname\") or info.get(\"name\") or \"\"),",
      "            \"peer_nickname\": xhs_peer_name(item, peer_uid),"
    ],
    [
      "    result: list[dict] = []\n    seen: set[str] = set()",
      "    from mediahub.contact_details import xhs_peer_name\n    result: list[dict] = []\n    seen: set[str] = set()"
    ],
    [
      "        direction = \"out\" if self_uid and sender == self_uid else \"in\"\n        if not self_uid and peer_uid:\n            direction = \"in\" if sender == peer_uid else \"out\"",
      "        from mediahub.contact_details import xhs_message_direction\n        direction = xhs_message_direction(sender, receiver, peer_uid, self_uid)"
    ]
  ]
}

def transform_identity(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 4)


UNREAD_CONSISTENCY_EDITS = {
  "app/engine/dm_automation.py": [
    [
      "                        if counts and counts != previous:\n",
      "                        if counts:\n"
    ],
    [
      "                        setattr(old, field, item.get(field) or (0 if field in {\n                            \"last_time\", \"unread_count\"} else \"\"))",
      "                        if field == \"unread_count\" and not item.get(\"unread_observed\", True):\n                            continue\n                        setattr(old, field, item.get(field) or (0 if field in {\n                            \"last_time\", \"unread_count\"} else \"\"))"
    ],
    [
      "                        cache[\"unread\"] = body\n                        counts = unread_counts(body)",
      "                        cache[\"unread\"] = body\n                        cache[\"native_unread_at\"] = time.monotonic()\n                        counts = unread_counts(body)"
    ]
  ],
  "app/browser/xhs_im.py": [
    [
      "        unread = item.get(\"unread_count\")\n        if unread is None:\n            unread = unread_map.get(peer_uid, unread_map.get(conv_id, 0))\n        if isinstance(unread, dict):\n            unread = unread.get(\"count\") or unread.get(\"unread_count\") or 0\n        try:\n            unread = max(0, int(unread or 0))\n        except (TypeError, ValueError):\n            unread = 0",
      "        from mediahub.xhs_unread import conversation_unread\n        unread = conversation_unread(item, unread_map, peer_uid, conv_id)"
    ],
    [
      "            \"unread_count\": unread,\n            \"conv_short_id\": \"\",",
      "            \"unread_count\": unread if unread is not None else 0,\n            \"unread_observed\": unread is not None,\n            \"conv_short_id\": \"\","
    ],
    [
      "        for payload in payloads:\n            if payload.get(\"success\") is False",
      "        if time.monotonic() - cache.get(\"native_unread_at\", -1e9) <= 10:\n            unread_payload = cache.get(\"unread\", unread_payload)\n        for payload in payloads:\n            if payload.get(\"success\") is False"
    ]
  ]
}

def transform_consistent_unread(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 5)


RECONNECT_EDITS = [
  [
    "    def postpone(self, account_id: int, *, now: float | None = None) -> None:\n        connected = bool((self._realtime_status.get(account_id) or {}).get(\"connected\"))",
    "    def postpone(self, account_id: int, *, now: float | None = None) -> None:\n        if self._logged_out_suspended(account_id):\n            return\n        connected = bool((self._realtime_status.get(account_id) or {}).get(\"connected\"))"
  ],
  [
    "            if enabled and previous is not page:\n                old_callback = self._observer_callbacks.get(account_id)",
    "            if enabled and previous is not page:\n                self._active_sockets.pop(account_id, None)\n                old_callback = self._observer_callbacks.get(account_id)"
  ],
  [
    "                    if self._observer_pages.get(account_id) is not page or not isinstance(body, dict) or body.get(\"success\") is False",
    "                    if self._observer_pages.get(account_id) is not page or not bool(self.cfg.engine.xhs_dm_realtime_enabled) or not isinstance(body, dict) or body.get(\"success\") is False"
  ],
  [
    "                    def on_close(*_args: Any) -> None:\n                        if self._active_sockets.get(account_id) != socket_id:\n                            return\n                        status[\"connected\"] = False",
    "                    def on_close(*_args: Any) -> None:\n                        if self._observer_pages.get(account_id) is not page or self._active_sockets.get(account_id) != socket_id:\n                            return\n                        self._active_sockets.pop(account_id, None)\n                        status[\"connected\"] = False"
  ],
  [
    "            current_url = str(getattr(page, \"url\", \"\") or \"\")\n            if \"xiaohongshu.com/chat\" not in current_url:\n                await page.goto(CHAT_URL, wait_until=\"domcontentloaded\", timeout=30000)\n                await self.browser.xhs_interaction.pause(0.25, 0.5)\n            elif attached:\n                # The socket may have been created before this process attached\n                # to a restored tab. One controlled reload establishes an\n                # observable connection; later polls are navigation-free.\n                await page.reload(wait_until=\"domcontentloaded\", timeout=30000)",
    "            from mediahub.xhs_realtime_patch import reconnect_reload_due\n            cache = _page_cache(page)\n            current_url = str(getattr(page, \"url\", \"\") or \"\")\n            if \"xiaohongshu.com/chat\" not in current_url:\n                cache[\"realtime_navigation_at\"] = time.monotonic()\n                await page.goto(CHAT_URL, wait_until=\"domcontentloaded\", timeout=30000)\n                await self.browser.xhs_interaction.pause(0.25, 0.5)\n            elif attached or reconnect_reload_due(enabled, self._realtime_status.get(account_id), cache.get(\"realtime_navigation_at\"), time.monotonic()):\n                # This is inside the original guarded poll and account page lease.\n                # Allow native reconnection first; throttle recovery navigations.\n                cache[\"realtime_navigation_at\"] = time.monotonic()\n                self._active_sockets.pop(account_id, None)\n                self._realtime_status.setdefault(account_id, {}).update(connected=False, state=\"connecting\")\n                await page.reload(wait_until=\"domcontentloaded\", timeout=30000)"
  ],
  [
    "        if not isinstance(frame, dict) or int(frame.get(\"t\") or 0) == 0:\n            return False",
    "        if not isinstance(frame, dict):\n            return False\n        try:\n            if int(frame.get(\"t\") or 0) == 0:\n                return False\n        except (TypeError, ValueError, OverflowError):\n            return False"
  ]
]


def reconnect_reload_due(enabled, status, last_navigation, now):
    """Only recover an explicitly disconnected resident page, at most every 120s."""
    if not enabled or not isinstance(status, dict) or status.get("connected"):
        return False
    if status.get("state") not in ("connecting", "reconnecting"):
        return False
    return isinstance(last_navigation, (int, float)) and now - last_navigation >= 120


# Preserve verified new messages from incomplete history without marking it complete.
PARTIAL_HISTORY_EDITS = [
  [
    "                # A stale history response must never advance the frontier past\n                # a message not actually returned by the platform.\n                if max((int(msg.get(\"store_id\") or 0) for msg in parsed.get(\"messages\", [])), default=0) < new_max:\n                    continue\n                incoming_ids: list[str] = []",
    "                # A partial response may contain genuine new incoming DMs.\n                # Keep the frontier unchanged until the advertised maximum\n                # is observed; preserve native auto-reply behavior.\n                from mediahub.xhs_realtime_patch import verified_partial_history\n                frontier_complete = max((int(msg.get(\"store_id\") or 0) for msg in parsed.get(\"messages\", [])), default=0) >= new_max\n                if not frontier_complete:\n                    if bool(self.cfg.engine.xhs_dm_auto_reply_enabled):\n                        continue\n                    verified = verified_partial_history(parsed.get(\"messages\", []),\n                        old_max, new_max, str(item.get(\"peer_uid\") or item[\"conv_id\"]),\n                        str(meta.get(\"self_uid\") or account.uid or \"\"))\n                    if not verified:\n                        continue\n                    parsed = {**parsed, \"messages\": verified}\n                incoming_ids: list[str] = []"
  ],
  [
    "                for msg_id in incoming_ids:\n                    outcome = self._evaluate_message(",
    "                for msg_id in incoming_ids if frontier_complete else ():\n                    outcome = self._evaluate_message("
  ],
  [
    "                    if stored_conv:\n                        stored_conv.raw_json = str(item.get(\"raw_json\") or \"\")",
    "                    if stored_conv and frontier_complete:\n                        stored_conv.raw_json = str(item.get(\"raw_json\") or \"\")"
  ]
]


def verified_partial_history(messages, old_max, new_max, peer_uid, self_uid):
    """Accept only scoped, real, newer single-chat incoming records."""
    if not peer_uid or not self_uid or peer_uid == self_uid:
        return []
    result=[]
    for msg in messages:
        if not isinstance(msg,dict):
            continue
        store=msg.get("store_id")
        mid=msg.get("server_msg_id")
        stamp=msg.get("create_time")
        if (type(store) is int and old_max<store<new_max
                and isinstance(mid,str) and bool(mid.strip())
                and not mid.startswith(("last:","ws:"))
                and type(stamp) is int and stamp>0
                and msg.get("direction")=="in"
                and msg.get("sender_uid")==peer_uid
                and msg.get("receiver_uid")==self_uid
                and not msg.get("group_chat")):
            result.append(msg)
    return result


# Allow native push to interrupt only an idle reconnect delay.
WAKE_PRIORITY_EDITS = [
  [
    "        self._pending_wakes: dict[int, tuple[str, float]] = {}\n",
    "        self._pending_wakes: dict[int, tuple[str, float]] = {}\n        self._wake_signals: dict[int, asyncio.Event] = {}\n"
  ],
  [
    "        previous = self._wake_tasks.get(account_id)\n        if previous is not None and not previous.done():\n            return\n\n        async def run() -> None:",
    "        previous = self._wake_tasks.get(account_id)\n        if previous is not None and not previous.done():\n            if reason == \"push\" and account_id in self._wake_signals:\n                self._wake_signals[account_id].set()\n            return\n        signal = asyncio.Event()\n        self._wake_signals[account_id] = signal\n\n        async def run() -> None:"
  ],
  [
    "                    await asyncio.sleep(max(0.1, wait))\n                    if not bool(self.cfg.engine.xhs_dm_realtime_enabled):",
    "                    if why == \"reconnect\":\n                        # A real push supersedes a sleeping reconnect, but never\n                        # cancel an active guarded callback or database write.\n                        signal.clear()\n                        try:\n                            await asyncio.wait_for(signal.wait(), timeout=max(0.1, wait))\n                        except asyncio.TimeoutError:\n                            pass\n                        if self._pending_wakes.get(account_id, (None, 0))[0] == \"push\":\n                            continue\n                    else:\n                        await asyncio.sleep(max(0.1, wait))\n                    if not bool(self.cfg.engine.xhs_dm_realtime_enabled):"
  ],
  [
    "                    self._wake_tasks.pop(account_id, None)\n                    self._pending_wakes.pop(account_id, None)\n",
    "                    self._wake_tasks.pop(account_id, None)\n                    self._pending_wakes.pop(account_id, None)\n                    self._wake_signals.pop(account_id, None)\n"
  ],
  [
    "        self._pending_wakes.pop(account_id, None)\n        task = self._wake_tasks.pop(account_id, None)\n",
    "        self._pending_wakes.pop(account_id, None)\n        self._wake_signals.pop(account_id, None)\n        task = self._wake_tasks.pop(account_id, None)\n"
  ],
  [
    "        self._wake_tasks.clear()\n        self._pending_wakes.clear()\n",
    "        self._wake_tasks.clear()\n        self._pending_wakes.clear()\n        self._wake_signals.clear()\n"
  ]
]


# Recheck native logout suspension before any queued background wake.
LOGOUT_WAKE_EDITS = [
  [
    "        if self._wake_callback is None or not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n            return\n        # A newer frame",
    "        if (self._wake_callback is None or not bool(self.cfg.engine.xhs_dm_realtime_enabled)\n                or (self._realtime_status.get(account_id) or {}).get(\"state\") == \"logged_out\"):\n            return\n        # A newer frame"
  ],
  [
    "                    if not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n                        break\n                    if why == \"reconnect\"",
    "                    if (not bool(self.cfg.engine.xhs_dm_realtime_enabled)\n                            or (self._realtime_status.get(account_id) or {}).get(\"state\") == \"logged_out\"):\n                        break\n                    if why == \"reconnect\""
  ],
  [
    "                        self._active_sockets.pop(account_id, None)\n                        status[\"connected\"] = False\n                        status[\"state\"] = \"reconnecting\"",
    "                        self._active_sockets.pop(account_id, None)\n                        status[\"connected\"] = False\n                        if not bool(self.cfg.engine.xhs_dm_realtime_enabled):\n                            return\n                        if (self._realtime_status.get(account_id) or {}).get(\"state\") == \"logged_out\":\n                            return\n                        status[\"state\"] = \"reconnecting\""
  ]
]


CHAT_BADGE_WAKE_EDITS = [
    [
        '                    if old is not None and any(v > old.get(k, 0) for k, v in frontier.items()):\n',
        '                    from mediahub.xhs_unread import native_chat_unread_edge\n'
        '                    unread_increased = native_chat_unread_edge(cache, rows)\n'
        '                    frontier_advanced = old is not None and any(v > old.get(k, 0) for k, v in frontier.items())\n'
        '                    if unread_increased or frontier_advanced:\n',
    ],
]


TRACE_EDITS = [
    ["                            if increased:\n                                self._schedule_wake(account_id, \"push\", delay=0.3)\n",
     "                            if increased:\n                                from mediahub.xhs_dm_trace import emit\n                                emit(account_id, \"signal\", \"unread_map_rise\")\n                                self._schedule_wake(account_id, \"push\", delay=0.3)\n"],
    ["                    if unread_increased or frontier_advanced:\n                        self._schedule_wake(account_id, \"push\", delay=0.3)\n",
     "                    if unread_increased or frontier_advanced:\n                        from mediahub.xhs_dm_trace import emit\n                        if unread_increased:\n                            emit(account_id, \"signal\", \"chat_badge_rise\")\n                        if frontier_advanced:\n                            emit(account_id, \"signal\", \"chat_frontier_advance\")\n                        self._schedule_wake(account_id, \"push\", delay=0.3)\n"],
    ["                    status.update({\"mode\": \"realtime\", \"connected\": True,\n                                   \"state\": \"connected\", \"url\": url})\n",
     "                    status.update({\"mode\": \"realtime\", \"connected\": True,\n                                   \"state\": \"connected\", \"url\": url})\n                    from mediahub.xhs_dm_trace import emit\n                    emit(account_id, \"signal\", \"socket_connected\")\n"],
    ["                        status[\"last_push_at\"] = now.isoformat()\n                        self._schedule_wake(\n",
     "                        status[\"last_push_at\"] = now.isoformat()\n                        emit(account_id, \"signal\", \"websocket_message\")\n                        self._schedule_wake(\n"],
    ["                        status[\"state\"] = \"reconnecting\"\n                        self._schedule_wake(account_id, \"reconnect\", delay=5.0)\n",
     "                        status[\"state\"] = \"reconnecting\"\n                        emit(account_id, \"signal\", \"socket_disconnected\")\n                        self._schedule_wake(account_id, \"reconnect\", delay=5.0)\n"],
    ["        if pending is None or reason == \"push\" or pending[0] != \"push\":\n            self._pending_wakes[account_id] = (reason, delay)\n",
     "        if pending is None or reason == \"push\" or pending[0] != \"push\":\n            self._pending_wakes[account_id] = (reason, delay)\n            from mediahub.xhs_dm_trace import emit\n            emit(account_id, \"queued\", reason)\n"],
]


# A business frame can arrive before the web client refreshes its signed
# conversation list. Keep this as a new stage: old, fully patched installs
# must upgrade just as cleanly as a pristine pinned checkout.
PUSH_LIST_EDITS = {
    "app/engine/dm_automation.py": [
        ['        self._wake_signals: dict[int, asyncio.Event] = {}\n',
         '        self._wake_signals: dict[int, asyncio.Event] = {}\n'
         '        self._dm_refresh_at: dict[int, float] = {}\n'],
        ['        self._wake_signals.clear()\n',
         '        self._wake_signals.clear()\n        self._dm_refresh_at.clear()\n'],
        ['                        self._next_poll, self._last_poll_monotonic):\n',
         '                        self._next_poll, self._last_poll_monotonic, self._dm_refresh_at):\n'],
        ['                    if path not in (_CHATS_PATH, _UNREAD_PATH) or int(getattr(response, "status", 0) or 0) != 200:\n',
         '                    if path not in (_CHATS_PATH, _UNREAD_PATH):\n'
         '                        return\n'
         '                    if int(getattr(response, "status", 0) or 0) != 200:\n'
         '                        _page_cache(page)["dm_rejected_at"] = time.monotonic()\n'],
        ['or str(body.get("code", "0")) not in ("0", ""):\n                        return\n                    cache = _page_cache(page)\n',
         'or str(body.get("code", "0")) not in ("0", ""):\n'
         '                        _page_cache(page)["dm_rejected_at"] = time.monotonic()\n'
         '                        return\n                    cache = _page_cache(page)\n'],
        ['                                emit(account_id, "signal", "unread_map_rise")\n',
         '                                cache["dm_signal_at"] = cache["native_unread_at"]\n'
         '                                emit(account_id, "signal", "unread_map_rise")\n'],
        ['                    if unread_increased or frontier_advanced:\n',
         '                    if unread_increased or frontier_advanced:\n'
         '                        cache["dm_signal_at"] = cache["native_chats_at"]\n'],
        ['                        emit(account_id, "signal", "websocket_message")\n',
         '                        _page_cache(page)["dm_signal_at"] = time.monotonic()\n'
         '                        emit(account_id, "signal", "websocket_message")\n'],
        ['            convs, error = await fetch_conversations_in_page(\n'
         '                page, pages=5 if global_baseline else 1)\n',
         '            from mediahub.xhs_realtime_patch import PushListCheck\n'
         '            check = None\n'
         '            if trigger == "push" and not global_baseline and not self.cfg.engine.xhs_dm_auto_reply_enabled:\n'
         '                check = PushListCheck(self, account_id)\n'
         '            convs, error = await fetch_conversations_in_page(\n'
         '                page, pages=5 if global_baseline else 1, push_check=check)\n'],
        ['            message_count = queued = drafts = 0\n',
         '            message_count = queued = drafts = 0\n'
         '            history_failed = history_partial = 0\n'],
        ['                if hist_error:\n                    continue\n',
         '                if hist_error:\n                    history_failed += 1\n                    continue\n'],
        ['                if not frontier_complete:\n',
         '                if not frontier_complete:\n                    history_partial += 1\n'],
        ['                "events": events, "trigger": trigger,\n',
         '                "events": events, "trigger": trigger,\n'
         '                "dm_list": check.status if check else None,\n'
         '                "dm_histories": len(updates), "dm_failed": history_failed,\n'
         '                "dm_partial": history_partial,\n'],
    ],
    "app/browser/xhs_im.py": [
        ['async def fetch_conversations_in_page(\n    page: Any, *, pages: int = 1\n',
         'async def fetch_conversations_in_page(\n    page: Any, *, pages: int = 1, push_check=None\n'],
        ['        payloads = list(captured_chats)\n'
         '        if not payloads and time.monotonic() - cache.get("native_chats_at", -1e9) <= 10:\n',
         '        if push_check is not None and on_chat:\n'
         '            await push_check.reconcile(page, cache, captured_chats, chat_event, CHAT_URL)\n'
         '            if push_check.status == "guarded":\n'
         '                return [], ""\n'
         '        payloads = list(captured_chats)\n'
         '        if not payloads and (push_check is None or push_check.fresh(cache)) and time.monotonic() - cache.get("native_chats_at", -1e9) <= 10:\n'],
        ['        if not payloads and cache.get("chats"):\n',
         '        if not payloads and push_check is None and cache.get("chats"):\n'],
        ['        if not payloads and on_chat:\n',
         '        if not payloads and on_chat and push_check is None:\n'],
    ],
}


class PushListCheck:
    """One recovery inside the existing guarded account lease, never a new API."""
    COOLDOWN = 120

    def __init__(self, owner, account_id):
        self.owner = owner
        self.account_id = account_id
        self.status = "observed"

    @staticmethod
    def fresh(cache):
        observed = cache.get("native_chats_at", -1e9)
        return (isinstance(cache.get("native_chats"), dict)
                and observed >= cache.get("dm_signal_at", 0)
                and 0 <= time.monotonic() - observed <= 10)

    def allowed(self, page, cache, chat_url):
        engine = self.owner.cfg.engine
        url = str(getattr(page, "url", "") or "").split("?", 1)[0].split("#", 1)[0]
        return (self.owner._observer_pages.get(self.account_id) is page
                and engine.xhs_dm_monitor_enabled and engine.xhs_dm_realtime_enabled
                and not engine.xhs_dm_auto_reply_enabled
                and not self.owner._logged_out_suspended(self.account_id)
                and (url == chat_url or url.startswith(chat_url + "/"))
                and time.monotonic() - cache.get("dm_rejected_at", -1e9) >= self.COOLDOWN)

    def source(self, cache, captured):
        if not captured:
            return "observed" if self.fresh(cache) else None
        # A 200 response lacking the list shape is not an empty inbox.
        if any(isinstance(body.get("data"), dict)
               and isinstance(body["data"].get("chats"), list) for body in captured):
            return "observed"
        return "unconfirmed"

    async def reconcile(self, page, cache, captured, event, chat_url):
        # Wait for the page's normal XHR first (including during debounce).
        # Never refresh a login/verification wall or interrupt someone typing.
        available = self.source(cache, captured)
        if available:
            self.status = available
            return
        self.status = "guarded"
        if not self.allowed(page, cache, chat_url):
            return
        last = max(self.owner._dm_refresh_at.get(self.account_id, -1e9),
                   cache.get("realtime_navigation_at", -1e9))
        if time.monotonic() - last < self.COOLDOWN:
            self.status = "cooldown"
            return
        try:
            ready = await asyncio.wait_for(page.evaluate("""() => {
                const visible = n => n.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
                if (!document.body || [...document.querySelectorAll(
                    'iframe[src*="captcha"],[class*="captcha"],[class*="verify-modal"],[class*="login-modal"]'
                )].some(visible)) return false;
                if (/登录后查看消息|手机号登录|安全验证|访问受限|请完成验证|操作频繁/.test(document.body.innerText)) return false;
                return ![...document.querySelectorAll('textarea,[contenteditable=true]')].some(
                    n => (document.hasFocus() && n === document.activeElement) || (n.value || n.textContent || '').trim());
            }"""), timeout=1.5)
        except Exception:
            return
        if ready is not True or not self.allowed(page, cache, chat_url):
            return
        available = self.source(cache, captured)
        if available:
            self.status = available
            return
        # Same fixed /chat fallback as the native reader, but before an
        # unversioned snapshot can mask the wake, and limited across page swaps.
        self.owner._dm_refresh_at[self.account_id] = cache["realtime_navigation_at"] = time.monotonic()
        event.clear()
        await page.goto(chat_url, wait_until="domcontentloaded", timeout=30000)
        if self.allowed(page, cache, chat_url):
            try:
                await asyncio.wait_for(event.wait(), timeout=7.5)
            except asyncio.TimeoutError:
                pass
        if self.allowed(page, cache, chat_url):
            self.status = "refreshed" if self.source(cache, captured) == "observed" else "unconfirmed"


def _transform_version(raw, original_sha, edits, relative, version):
    engine=relative=="app/engine/dm_automation.py"
    stages=(edits, UNREAD_EDITS if engine else (), NICKNAME_EDITS if engine else (),
            IDENTITY_EDITS.get(relative,()), UNREAD_CONSISTENCY_EDITS.get(relative,()),
            RECONNECT_EDITS if engine else (), PARTIAL_HISTORY_EDITS if engine else (), WAKE_PRIORITY_EDITS if engine else (), LOGOUT_WAKE_EDITS if engine else (), CHAT_BADGE_WAKE_EDITS if engine else (), TRACE_EDITS if engine else (),
            PUSH_LIST_EDITS.get(relative, ()))
    return transform_staged(raw, original_sha, stages[:version], relative)


def transform_reconnect(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 6)


def transform_partial_history(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 7)


def transform_wake_priority(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 8)


def transform_logout_wake(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 9)


def transform_chat_badge_wake(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 10)


def transform_traced(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 11)


def transform_push_list(raw, original_sha, edits, relative):
    return _transform_version(raw, original_sha, edits, relative, 12)


# Separate native maintenance from the long-running general monitor loop.
MONITOR_PATH = "app/engine/monitor.py"
MONITOR_SHA = "9ab4681926c03e008c8418fea2af80756cf279bd"
MONITOR_EDITS = [
  [
    "        self._task: Optional[asyncio.Task] = None\n",
    "        self._task: Optional[asyncio.Task] = None\n        self._xhs_dm_task: Optional[asyncio.Task] = None\n"
  ],
  [
    "            self._task = asyncio.create_task(self._loop())\n",
    "            self._task = asyncio.create_task(self._loop())\n            self._xhs_dm_task = asyncio.create_task(self._xhs_dm_loop())\n"
  ],
  [
    "        if self._publish_worker_task:\n            pub_task = self._publish_worker_task\n",
    "        if self._xhs_dm_task:\n            dm_task = self._xhs_dm_task\n            dm_task.cancel()\n            if dm_task is not asyncio.current_task():\n                await asyncio.gather(dm_task, return_exceptions=True)\n            self._xhs_dm_task = None\n        if self._publish_worker_task:\n            pub_task = self._publish_worker_task\n"
  ],
  [
    "                    await self._process_xhs_dm_automation()\n",
    "                    # XHS inbox maintenance runs independently below.\n"
  ],
  [
    "    async def poll_xhs_dm_now(self, account_id: int, *, trigger: str = \"manual\") -> dict:\n",
    "    async def _xhs_dm_loop(self):\n        # Preserve native due checks, account locks and risk admission.\n        # Slow work collection/publishing cannot starve DM maintenance.\n        while self._running:\n            try:\n                await self._process_xhs_dm_automation()\n            except Exception:\n                log.exception(\"XHS DM maintenance failed\")\n            await asyncio.sleep(15)\n\n    async def poll_xhs_dm_now(self, account_id: int, *, trigger: str = \"manual\") -> dict:\n"
  ]
]


# v0.13 uses a tuple of independent maintenance callbacks; keep the
# dedicated local XHS DM worker and remove only that callback from the tuple.
MONITOR_V013_EDITS = [*MONITOR_EDITS[:3],
    ["            self._check_work_health, self._process_xhs_dm_automation, self._process_publish,\n",
     "            self._check_work_health, self._process_publish,\n"],
    *MONITOR_EDITS[4:]]

def transform_monitor(raw, *, expected=None):
    expected=expected or MONITOR_SHA
    edits=MONITOR_V013_EDITS if expected==MONITOR_SHA else MONITOR_EDITS
    return transform_staged(raw, expected, (edits,), MONITOR_PATH)



MONITOR_TRACE_EDITS = [
    ["        if trigger != \"push\":\n            self.dm_automation.postpone(account_id)\n        if error.startswith(\"risk_deferred:\"):\n            return {\"ok\": True, \"skipped\": True,\n                    \"reason\": error.split(\":\", 1)[-1]}\n        if error and not result:\n            return {\"ok\": False, \"error\": error}\n        self._publish_dm_events(result)\n",
     "        if trigger != \"push\":\n            self.dm_automation.postpone(account_id)\n        from mediahub.xhs_dm_trace import emit_result\n        if error.startswith(\"risk_deferred:\"):\n            reason = error.split(\":\", 1)[-1]\n            emit_result(account_id, trigger, deferred_reason=reason)\n            return {\"ok\": True, \"skipped\": True, \"reason\": reason}\n        emit_result(account_id, trigger, result, error=error)\n        if error and not result:\n            return {\"ok\": False, \"error\": error}\n        self._publish_dm_events(result)\n"],
]


# The native scheduler polls all five watch families once per tick.
# Check all enabled flags in one statement. Keep every maintenance,
# posting, health and inbox task, and fall back to native scans on error.
IDLE_SCAN_EDITS=[
    ("            for step in (scans + maintenance if maintenance_due else scans):",
     """            from mediahub.xhs_realtime_patch import active_scans
            ready_scans = active_scans(scans, get_session)
            for step in (ready_scans + maintenance if maintenance_due else ready_scans):""")
]


def active_scans(scans, get_session):
    try:
        from app.models import MonitorTarget,CommentWatch,DanmakuWatch,WorkGrowthWatch,FeedCollectionTask
        from sqlalchemy import select,exists
        families=(MonitorTarget,CommentWatch,DanmakuWatch,WorkGrowthWatch,FeedCollectionTask)
        if len(scans)!=len(families):
            return scans
        with get_session() as session:
            flags=session.execute(select(*(exists().where(model.enabled.is_(True))
                                         for model in families))).one()
        if len(flags)!=len(scans):
            return scans
        return tuple(scan for scan,active in zip(scans,flags) if active)
    except Exception:
        return scans


def transform_monitor_traced(raw):
    return transform_staged(raw, MONITOR_SHA, (MONITOR_V013_EDITS, MONITOR_TRACE_EDITS, IDLE_SCAN_EDITS), MONITOR_PATH)


def repair_xhs_realtime(source):
    source = Path(source).resolve()
    prepared = []
    for relative, original_sha, edits in PATCHES:
        target = source_file(source,relative)
        if target is None:
            return "skipped_missing_or_unsafe"
        raw = target.read_bytes()
        changed, status = transform_push_list(raw, original_sha, edits, relative)
        if status not in ("applied", "already_fixed"):
            return status
        if changed is not None:
            prepared.append((target, raw, changed))
    target = source_file(source,MONITOR_PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw = target.read_bytes()
    changed,status = transform_monitor_traced(raw)
    if status not in ("applied","already_fixed"):
        return status
    if changed is not None:
        prepared.append((target,raw,changed))
    if not prepared:
        return "already_fixed"
    for target, raw, changed in prepared:
        status=replace_source(target,raw,changed)
        if status!="applied":
            return status
    return "applied"
