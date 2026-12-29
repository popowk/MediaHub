"""Version-checked XHS profile and creator-center traffic repairs for CreatorHub."""
from __future__ import annotations

import logging
from collections import OrderedDict
import json
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
import re
from pathlib import Path

from .source_patch import blob_sha, replace_source, source_file

log = logging.getLogger("mediahub.xhs_stats_patch")

PATCHES = {
    "app/services/account_profiles.py": ("4e559788c3f1be35b6cc51ab10662b497506dd6f", ()),
    "app/browser/xhs_fetcher.py": (
        "5d9532a68448c520ddb1a5818c26afc642848db1",
        (),
    ),
    "app/engine/health_probes.py": (
        "78864a4e5c8773f84bd99daaf2274c7659f96652",
        (
            ('''            if items:
                snap.total_like = sum((w.get("like_count") or 0) for w in items)
                snap.total_comment = sum((w.get("comment_count") or 0) for w in items)
                snap.total_play = sum((w.get("play_count") or 0) for w in items)''',
             '''            if items:
                snap.total_like = sum((w.get("like_count") or 0) for w in items)
                snap.total_comment = sum((w.get("comment_count") or 0) for w in items)
                # XHS profile cards omit read counts; don't replace a previously
                # enriched daily traffic snapshot with the placeholder zero.
                if platform != "xhs" or any(int(w.get("play_count") or 0) > 0 for w in items):
                    snap.total_play = sum((w.get("play_count") or 0) for w in items)'''),
        ),
    ),
    "app/api/account_works.py": (
        "bcf2a5597dd200593a8f3e20290fb355111e2cdc",
        (
            ('''from app.browser import fetch_account_works, fetch_douyin_account_works_api''',
             '''from app.browser import fetch_account_works, fetch_creator_published, fetch_douyin_account_works_api'''),
            ('''        return await fetch_account_works(
            app_runtime.browser,
            identity,
            platform,
            uid,
            block_media=bool(getattr(app_runtime.cfg.engine, "block_media_resources", False)),
            author_stats_out=tk_author_stats if platform == "tiktok" else None,
        )''',
             '''        items, fetch_error = await fetch_account_works(
            app_runtime.browser,
            identity,
            platform,
            uid,
            block_media=bool(getattr(app_runtime.cfg.engine, "block_media_resources", False)),
            author_stats_out=tk_author_stats if platform == "tiktok" else None,
        )
        if platform == "xhs" and items and acc.creator_storage_state and identity is not None:
            from mediahub.xhs_stats_patch import enrich_xhs_work_metrics
            items = await enrich_xhs_work_metrics(
                items, fetch_creator_published, app_runtime.browser, identity,
                creator_login=True,
                block_media=bool(getattr(app_runtime.cfg.engine, "block_media_resources", False)),
            )
        return items, fetch_error'''),
            ('''                if existing:
                    for k, v in w.items():
                        setattr(existing, k, v)''',
             '''                if existing:
                    for k, v in w.items():
                        # XHS public note cards omit read counts; never replace a
                        # previously enriched count with the placeholder zero.
                        if (platform == "xhs" and k == "play_count"
                                and not int(v or 0) and int(existing.play_count or 0) > 0):
                            continue
                        setattr(existing, k, v)'''),
        ),
    ),
}

# Upgrade the known 0.1.519 patch without overwriting unrelated local changes.
UPGRADE_EDITS = {
    "app/engine/health_probes.py": (
        ('''                    for k, v in w.items():
                        setattr(rec, k, v)''',
         '''                    for k, v in w.items():
                        # The public XHS profile reader has no reliable read count.
                        if platform == "xhs" and k == "play_count":
                            continue
                        setattr(rec, k, v)'''),
    ),
    "app/api/account_works.py": (
        ('''        tk_author_stats: dict = {}''',
         '''        tk_author_stats: dict = {}
        xhs_metric_observations = {}
        xhs_creator_login = bool(acc.creator_storage_state) if platform == "xhs" else False'''),
        ('''        if platform == "xhs" and items and acc.creator_storage_state and identity is not None:''',
         '''        if platform == "xhs" and items and xhs_creator_login and identity is not None:'''),
        ('''                creator_login=True,
                block_media=bool(getattr(app_runtime.cfg.engine, "block_media_resources", False)),
            )
        return items, fetch_error''',
         '''                creator_login=True,
                block_media=bool(getattr(app_runtime.cfg.engine, "block_media_resources", False)),
                observations=xhs_metric_observations,
            )
        return items, fetch_error'''),
        ('''            s.commit()
        thumb_cache.schedule_thumb_prewarm(''',
         '''            s.commit()
        if platform == "xhs" and xhs_metric_observations:
            from mediahub.xhs_stats_patch import save_xhs_observations
            save_xhs_observations(account_id, xhs_metric_observations)
        thumb_cache.schedule_thumb_prewarm('''),
    ),
}



RECOVERY_EDITS = {
  "app/browser/xhs_fetcher.py": [
    [
      "        if \"creator.xiaohongshu.com\" not in url or \"/api/\" not in url:\n            return",
      "        if \"creator.xiaohongshu.com\" not in url or \"/api/galaxy/creator/note/user/posted\" not in url:\n            return"
],
    [
      "for k in (\"user_id\", \"red_id\", \"nickname\", \"images\", \"guest\"):",
      "for k in (\"user_id\", \"red_id\", \"nickname\", \"images\", \"guest\",\n                  \"fans\", \"fans_count\", \"fansCount\", \"fansNum\", \"follower_count\",\n                  \"followerCount\", \"notes\", \"note_count\", \"noteCount\", \"interactions\"):"
    ],
    [
      "        for key in (\"notes\", \"note_infos\", \"noteList\", \"list\", \"items\", \"noteInfos\"):\n            arr = d.get(key)",
      "        from mediahub.xhs_stats_patch import creator_note_rows\n        for arr in creator_note_rows(d):"
    ],
    [
      "                if any(k in it for k in (\"noteId\", \"note_id\", \"id\")):\n                    for x in arr:\n                        nid = str(x.get(\"noteId\") or x.get(\"note_id\") or x.get(\"id\") or \"\")\n                        if nid:\n                            collected[nid] = x\n                    api_seen.append(f\"{url.split('?')[0].split('xiaohongshu.com')[-1]} key={key} n={len(arr)}\")\n                    break",
      "                from mediahub.xhs_stats_patch import note_id\n                for x in arr:\n                    nid = note_id(x)\n                    if nid:\n                        collected[nid] = x\n                api_seen.append(f\"{url.split('?')[0].split('xiaohongshu.com')[-1]} n={len(arr)}\")\n                if collected:\n                    break"
    ]
  ],
  "app/api/account_works.py": [
    [
      "        if platform == \"xhs\" and items and xhs_creator_login and identity is not None:",
      "        if platform == \"xhs\" and xhs_creator_login and identity is not None and not str(fetch_error or \"\").startswith((\"risk_\", \"verification_required\", \"rate_limit\")):"
    ],
    [
      "                observations=xhs_metric_observations,\n            )\n        return items, fetch_error",
      "                observations=xhs_metric_observations,\n                allow_creator_only=True,\n            )\n            if items:\n                fetch_error = \"\"\n        return items, fetch_error"
    ]
  ]
}

# These edits affect the CreatorHub native read and snapshot paths, not just MediaHub's report.
PATCHES["app/browser/hub_works.py"] = ("98a5bc3d0d705e2696ea8e4413e49b12f7868f0f", ())
NATIVE_EDITS = {
  "app/browser/hub_works.py": [
    [
      "            norm = _norm_xhs_work\n        elif platform == \"kuaishou\":",
      "            if author_stats_out is not None:\n                from mediahub.xhs_stats_patch import own_profile_metrics\n                author_stats_out.update(own_profile_metrics(_author, uid))\n            norm = _norm_xhs_work\n        elif platform == \"kuaishou\":"
    ]
  ],
  "app/api/account_works.py": [
    [
      "        xhs_metric_observations = {}",
      "        xhs_metric_observations = {}\n        xhs_author_stats = {}"
    ],
    [
      "            author_stats_out=tk_author_stats if platform == \"tiktok\" else None,",
      "            author_stats_out=tk_author_stats if platform == \"tiktok\" else xhs_author_stats if platform == \"xhs\" else None,"
    ],
    [
      "                elif not acc_row.aweme_count or acc_row.aweme_count < total_works:",
      "                elif platform == \"xhs\" and xhs_author_stats:\n                    if xhs_author_stats.get(\"follower_count\") is not None:\n                        acc_row.follower_count = xhs_author_stats[\"follower_count\"]\n                    acc_row.aweme_count = max(int(acc_row.aweme_count or 0), int(xhs_author_stats.get(\"aweme_count\") or 0), total_works)\n                    acc_dirty = True\n                elif not acc_row.aweme_count or acc_row.aweme_count < total_works:"
    ]
  ],
  "app/browser/xhs_fetcher.py": [
    [
      "                await responses.wait(\n                    10000, on_response, ready=lambda: bool(collected))\n                if collected:\n                    break\n                await _scroll_collection(mgr, page, collected, 4)\n                if collected:\n                    break",
      "                await responses.wait(\n                    10000, on_response, ready=lambda: bool(collected))\n                if not collected:\n                    await _scroll_collection(mgr, page, collected, 4)\n                if collected:\n                    # Follow the native UI pagination only, with a bounded page budget.\n                    from mediahub.xhs_stats_patch import collect_creator_pages\n                    await collect_creator_pages(page, responses, on_response, collected)\n                    break"
    ],
  ],
  "app/engine/health_probes.py": [
    [
      "                if platform != \"xhs\" or any(int(w.get(\"play_count\") or 0) > 0 for w in items):\n                    snap.total_play = sum((w.get(\"play_count\") or 0) for w in items)",
      "                if platform == \"xhs\":\n                    stored = s.exec(select(AccountWork).where(\n                        AccountWork.account_id == account_id,\n                        AccountWork.platform == platform)).all()\n                    # Public profile counts are missing; use the already collected creator-center totals.\n                    if any(int(w.play_count or 0) > 0 for w in stored):\n                        snap.total_play = sum(int(w.play_count or 0) for w in stored)\n                else:\n                    snap.total_play = sum((w.get(\"play_count\") or 0) for w in items)"
    ]
  ]
}

TRAFFIC_EDITS = {
  "app/browser/xhs_fetcher.py": [
    [
      "        if \"creator.xiaohongshu.com\" not in url or \"/api/galaxy/creator/note/user/posted\" not in url:\n            return",
      "        from mediahub.xhs_stats_patch import is_creator_note_response\n        if not is_creator_note_response(url) or resp.status != 200:\n            return"
    ],
    [
      "        d = data.get(\"data\") if isinstance(data, dict) else None\n        if not isinstance(d, dict):\n            return\n        from mediahub.xhs_stats_patch import creator_note_rows",
      "        d = data.get(\"data\") if isinstance(data, dict) else None\n        if not isinstance(d, (dict, list)) or data.get(\"success\") is False:\n            return\n        from mediahub.xhs_stats_patch import creator_note_rows"
    ],
    [
      "                    \"creator.xiaohongshu.com\" in r.url\n                    and \"/api/\" in r.url and r.status == 200))",
      "                    is_creator_note_response(r.url) and r.status == 200))"
    ],
    [
      "    collected: Dict[str, dict] = {}\n    api_seen: list = []\n    error = \"\"",
      "    from mediahub.xhs_stats_patch import is_creator_note_response\n    collected: Dict[str, dict] = {}\n    api_seen: list = []\n    error = \"\""
    ]
  ],
  "app/api/account_works.py": [
    [
      "        xhs_author_stats = {}",
      "        xhs_author_stats = {}\n        xhs_traffic = {}"
    ],
    [
      "                allow_creator_only=True,\n            )",
      "                allow_creator_only=True,\n                diagnostics=xhs_traffic,\n            )"
    ],
    [
      "        return {\"ok\": True, \"fetched\": len(items), \"added\": added,\n                \"source\": source,",
      "        if platform == \"xhs\" and not xhs_traffic:\n            xhs_traffic[\"reason\"] = \"creator_not_authorized\" if not xhs_creator_login else \"not_attempted\"\n        return {\"ok\": True, \"fetched\": len(items), \"added\": added,\n                **({\"xhs_traffic\": xhs_traffic} if platform == \"xhs\" else {}),\n                \"source\": source,"
    ]
  ]
}


# Shared account-work compatibility fixes, pinned to the same CreatorHub revision.
PATCHES["app/browser/ks_fetcher.py"] = ("c9c9a15645e5877f945b615dd2b5c2350dd5a25f", ())
KS_EDITS = {
  "app/browser/ks_fetcher.py": [
    [
      "                photo = it.get(\"photo\") if isinstance(it, dict) else None\n                if not isinstance(photo, dict):\n                    continue\n                pid = str(_rf(photo, \"id\", \"photoId\", \"photo_id\", default=\"\"))",
      "                if not isinstance(it, dict):\n                    continue\n                from mediahub.xhs_stats_patch import normalize_ks_feed\n                it = normalize_ks_feed(it)\n                photo = it.get(\"photo\") or {}\n                pid = str(_rf(photo, \"id\", \"photoId\", \"photo_id\", default=\"\"))"
    ],
    [
      "        for feed in _dig_feeds(data):\n            photo = (feed.get(\"photo\") or {}) if isinstance(feed, dict) else {}\n            pid = str(photo.get(\"id\") or feed.get(\"id\") or \"\")",
      "        for feed in _dig_feeds(data):\n            if not isinstance(feed, dict):\n                continue\n            from mediahub.xhs_stats_patch import normalize_ks_feed\n            feed = normalize_ks_feed(feed)\n            pid = _feed_id(feed)"
    ],
    [
      "                if collected and scroll_index + 1 >= min_scrolls and stagnant >= stagnant_limit:\n                    break",
      "                if scroll_index + 1 >= min_scrolls and stagnant >= stagnant_limit:\n                    break"
    ],
    [
      "                error = \"未拦截到作品数据(可能未登录/被风控/该用户无公开作品)\"",
      "                error = \"empty_feed:快手主页未返回可识别的作品数据\""
    ]
  ],
  "app/browser/hub_works.py": [
    [
      "    photo = (feed.get(\"photo\") or {}) if isinstance(feed, dict) else {}\n    pid = str(_first(photo, \"id\", default=\"\") or feed.get(\"id\") or \"\")",
      "    from mediahub.xhs_stats_patch import normalize_ks_feed\n    feed = normalize_ks_feed(feed)\n    photo = feed.get(\"photo\") or {}\n    pid = str(_first(photo, \"id\", \"photoId\", \"photo_id\", default=\"\") or \"\")"
    ]
  ]
}


# Prefer the creator's own dashboard and read explicitly labelled visible counts
# when the native list payload omits them. Older exact patch versions remain
# recognizable by reversing this final stage first.
DIRECT_CREATOR_EDITS = {
  "app/api/account_works.py": [
    [
      "        items, fetch_error = await fetch_account_works(\n            app_runtime.browser,\n            identity,\n            platform,\n            uid,\n            block_media=bool(getattr(app_runtime.cfg.engine, \"block_media_resources\", False)),\n            author_stats_out=tk_author_stats if platform == \"tiktok\" else xhs_author_stats if platform == \"xhs\" else None,\n        )\n        if platform == \"xhs\" and xhs_creator_login and identity is not None and not str(fetch_error or \"\").startswith((\"risk_\", \"verification_required\", \"rate_limit\")):\n            from mediahub.xhs_stats_patch import enrich_xhs_work_metrics\n            items = await enrich_xhs_work_metrics(\n                items, fetch_creator_published, app_runtime.browser, identity,\n                creator_login=True,\n                block_media=bool(getattr(app_runtime.cfg.engine, \"block_media_resources\", False)),\n                observations=xhs_metric_observations,\n                allow_creator_only=True,\n                diagnostics=xhs_traffic,\n            )\n            if items:\n                fetch_error = \"\"\n        return items, fetch_error",
      "        async def _public_works():\n            return await fetch_account_works(\n                app_runtime.browser,\n                identity,\n                platform,\n                uid,\n                block_media=bool(getattr(app_runtime.cfg.engine, \"block_media_resources\", False)),\n                author_stats_out=tk_author_stats if platform == \"tiktok\" else xhs_author_stats if platform == \"xhs\" else None,\n            )\n        if platform == \"xhs\" and identity is not None:\n            from mediahub.xhs_stats_patch import read_xhs_own_works\n            items, fetch_error, creator_used = await read_xhs_own_works(\n                _public_works, fetch_creator_published, app_runtime.browser, identity,\n                creator_login=xhs_creator_login,\n                block_media=bool(getattr(app_runtime.cfg.engine, \"block_media_resources\", False)),\n                observations=xhs_metric_observations, diagnostics=xhs_traffic,\n                blocked=lambda error: bool(error) and classify_platform_error(error)[0] in {RiskCategory.AUTH, RiskCategory.RISK},\n            )\n            if creator_used:\n                source = \"browser\"\n            return items, fetch_error\n        return await _public_works()"
    ]
  ],
  "app/browser/xhs_fetcher.py": [
    [
      "                if \"login\" in page.url or \"passport\" in page.url:\n                    error = \"logged_out:创作平台未登录\"\n                    break",
      "                failure = await _xhs_page_failure(page)\n                if failure:\n                    error = failure\n                    break"
    ],
    [
      "                from mediahub.xhs_stats_patch import note_id\n                for x in arr:\n                    nid = note_id(x)\n                    if nid:\n                        collected[nid] = x",
      "                from mediahub.xhs_stats_patch import merge_creator_note, note_id\n                for x in arr:\n                    nid = note_id(x)\n                    if nid:\n                        collected[nid] = merge_creator_note(collected.get(nid), x)"
    ],
    [
      "                    await collect_creator_pages(page, responses, on_response, collected)\n                    break",
      "                    from mediahub.xhs_stats_patch import read_visible_creator_metrics\n                    await read_visible_creator_metrics(page, collected)\n                    await collect_creator_pages(page, responses, on_response, collected, visible_reader=read_visible_creator_metrics)\n                    break"
    ]
  ]
}


DETAIL_CREATOR_EDITS = {
    "app/browser/xhs_fetcher.py": [
        ('''                    await collect_creator_pages(page, responses, on_response, collected, visible_reader=read_visible_creator_metrics)
                    break''',
         '''                    await collect_creator_pages(page, responses, on_response, collected, visible_reader=read_visible_creator_metrics)
                    from mediahub.xhs_stats_patch import probe_creator_note_detail
                    detail_error = await probe_creator_note_detail(page, collected, account_id=identity.account_id)
                    if detail_error:
                        error = detail_error
                    break''')
    ]
}


# Own-work collection repair for the exact pinned CreatorHub revision.
PATCHES["app/engine/work_sync.py"] = ("debe1544480ae75507faca3de011b3a1e72e6b5a", (
    ("                if not cli_used and (mode == \"browser\" or (mode == \"hybrid\" and api_error)):",
     "                if mode == \"browser\" or (mode == \"hybrid\" and api_error):"),
    ("                if not cli_used:\n                    fresh = [c for c in (parse_comment(rc) for rc in raw)\n                             if c and c[\"comment_id\"] not in known]",
     "                fresh = [c for c in (parse_comment(rc) for rc in raw)\n                         if c and c[\"comment_id\"] not in known]"),
    ("                CommentRecord.watch_id == 0,\n                CommentRecord.aweme_id == item_id)).all())",
     "                CommentRecord.watch_id == 0,\n                CommentRecord.platform == platform,\n                CommentRecord.aweme_id == item_id)).all())"),
    ("                    CommentRecord.watch_id == 0,\n                    CommentRecord.aweme_id == item_id,\n                    CommentRecord.comment_id == cid)).first()",
     "                    CommentRecord.watch_id == 0,\n                    CommentRecord.platform == platform,\n                    CommentRecord.aweme_id == item_id,\n                    CommentRecord.comment_id == cid)).first()"),
    ("            if acc.status == \"invalid\":\n                return {\"ok\": False, \"error\": \"账号登录态已失效\"}",
     "            if acc.platform != platform:\n                return {\"ok\": False, \"error\": \"作品与登录账号平台不一致\"}\n            if acc.status == \"invalid\":\n                return {\"ok\": False, \"error\": \"账号登录态已失效\"}"),
))


# v0.13 own-work reads use the same configured transport as public comments.
# Keep this staged so existing locally patched v0.12/v0.13 files remain recognizable.
OWN_COMMENT_EDITS = {
    "app/engine/work_sync.py": (
        ('''            elif platform == "xhs":
                source = "api"
                configured_mode = "api"
                client = self._xhs_client(identity, state, proxy)
                if client is None:
                    return {"ok": False, "fetched": 0, "added": 0,
                            "error": "小红书账号缺 a1 Cookie,无法抓评论",
                            "source": source, "configured_mode": configured_mode}
                fresh = await self._xhs_fetch_comments(client, item_id, xsec_token, known)''', '''            elif platform == "xhs":
                from mediahub.xhs_comment_read import read_own_comments
                from app.browser import fetch_xhs_comments
                from app.platforms.xhs import flatten_comments, parse_comment as parse_xhs_comment
                fresh, error, source, configured_mode, partial = await read_own_comments(
                    self, account_id, identity, state, proxy, item_id, xsec_token, known,
                    fetch_browser=fetch_xhs_comments, flatten=flatten_comments,
                    parse=parse_xhs_comment, classify=classify_platform_error,
                    hard_categories={RiskCategory.RISK, RiskCategory.AUTH, RiskCategory.NETWORK})
                if isinstance(error, str) and error.startswith("risk_deferred:"):
                    return {"ok": True, "skipped": True, "fetched": 0, "added": 0,
                            "reason": error.split(":", 1)[-1], "source": source,
                            "configured_mode": configured_mode}'''),
        ('''        fresh: list = []
        error = ""
        source = "browser"
        configured_mode = "browser"''', '''        fresh: list = []
        error = ""
        source = "browser"
        configured_mode = "browser"
        partial = False'''),
        ('''                "added": added, "error": error, "source": source,
                "configured_mode": configured_mode}''', '''                "added": added, "error": error, "source": source,
                "configured_mode": configured_mode, "partial": partial}'''),
    ),
}

# Native detail responses can arrive during ordinary creator-center loading.
# Retain only verified details for notes already present in the own-work list.
PASSIVE_DETAIL_EDITS = {
    "app/browser/xhs_fetcher.py": (
        ('''    from mediahub.xhs_stats_patch import is_creator_note_response
    collected: Dict[str, dict] = {}
    api_seen: list = []
    error = ""''',
         '''    from mediahub.xhs_stats_patch import is_creator_note_response, is_creator_detail_response, remember_creator_detail, merge_creator_details
    collected: Dict[str, dict] = {}
    detail_rows: Dict[str, dict] = {}
    api_seen: list = []
    error = ""'''),
        ('''        from mediahub.xhs_stats_patch import is_creator_note_response
        if not is_creator_note_response(url) or resp.status != 200:
            return''',
         '''        from mediahub.xhs_stats_patch import is_creator_note_response
        if resp.status != 200:
            return
        if not is_creator_note_response(url):
            from mediahub.xhs_stats_patch import is_creator_detail_response
            if is_creator_detail_response(url):
                try:
                    remember_creator_detail(detail_rows, url, await resp.json())
                except Exception:
                    pass
            return'''),
        ('''                    is_creator_note_response(r.url) and r.status == 200))''',
         '''                    (is_creator_note_response(r.url) or
                     is_creator_detail_response(r.url))
                    and r.status == 200))'''),
        ('''                    from mediahub.xhs_stats_patch import probe_creator_note_detail
                    detail_error = await probe_creator_note_detail(page, collected, account_id=identity.account_id)''',
         '''                    merge_creator_details(collected, detail_rows)
                    from mediahub.xhs_stats_patch import probe_creator_note_detail
                    detail_error = await probe_creator_note_detail(page, collected, account_id=identity.account_id)'''),
    ),
}

OBSERVATION_SAVE_EDITS = {
    "app/api/account_works.py": (
        ('''            save_xhs_observations(account_id, xhs_metric_observations)''',
         '''            xhs_traffic.update(save_xhs_observations(account_id, xhs_metric_observations))'''),
    ),
}

# The account-work reader can use the verified public profile as an ID
# allowlist even when Creator Center does not emit its list request. Keep
# the ordinary published-note and growth fetcher signatures compatible.
MANAGER_TRAFFIC_EDITS = {
    "app/browser/xhs_fetcher.py": (
        ("""async def fetch_creator_published(mgr: BrowserManager, identity: Identity,
                                  settle_ms: int = 2500, block_media: bool = True""",
         """async def fetch_creator_published(mgr: BrowserManager, identity: Identity,
                                  settle_ms: int = 2500, block_media: bool = True,
                                  *, traffic=None, own_note_ids=()"""),
        ("""    from mediahub.xhs_stats_patch import is_creator_note_response, is_creator_detail_response, remember_creator_detail, merge_creator_details""",
         """    if traffic is not None:
        from mediahub.xhs_creator_traffic import read_manager_traffic
        async with _visible_page_scope(mgr, identity, False) as page:
            return await read_manager_traffic(page, identity.account_id, own_note_ids,
                                              traffic, _xhs_page_failure, _ResponseInbox)
    from mediahub.xhs_stats_patch import is_creator_note_response, is_creator_detail_response, remember_creator_detail, merge_creator_details"""),
    ),
}

# Only a first-page, successful, work-scoped zero total confirms no comments.
PATCHES["app/browser/fetcher.py"] = ("206647bed8a5f0f3c2b110a4e5e0457d974537c0", (
    ('''    async def on_response(resp):
        nonlocal detail_item
        url = resp.url or ""
        if COMMENT_API in url:
            try:
                data = await resp.json()
            except Exception:
                return
            for c in (data.get("comments") or []):
                cid = str(c.get("cid") or "")
                if cid:
                    collected[cid] = c
            return
''',
     '''    from urllib.parse import parse_qs
    verified_empty = False
    comment_failure = ""

    async def on_response(resp):
        nonlocal detail_item, verified_empty, comment_failure
        url = resp.url or ""
        if COMMENT_API in url:
            try:
                u = urlsplit(url)
                if (u.scheme != "https" or u.netloc not in ("www.douyin.com", "douyin.com")
                        or u.path.rstrip("/") != "/" + COMMENT_API):
                    return
                query = parse_qs(u.query, keep_blank_values=True, max_num_fields=256)
                if query.get("aweme_id") != [str(aweme_id)]:
                    return
                if resp.status in (401, 403, 429):
                    comment_failure = ("logged_out:" if resp.status == 401 else "risk_http:") + "抖音评论接口受限"
                    return
                if resp.status != 200:
                    return
                data = await resp.json()
                rows = data.get("comments")
                code = data.get("status_code")
                if type(code) not in (int, str) or code not in (0, "0") or not isinstance(rows, list):
                    return
                if any(str(data[k]) != str(aweme_id) for k in ("aweme_id","item_id") if k in data):
                    return
                def zero(v):
                    return type(v) in (str, int) and v in (0, "0")
                if (not rows and zero(data.get("total")) and zero(data.get("has_more"))
                        and query.get("cursor", ["0"]) == ["0"]):
                    verified_empty = True
                for c in rows:
                    if not isinstance(c, dict) or str(c.get("aweme_id", aweme_id)) != str(aweme_id):
                        continue
                    cid = str(c.get("cid") or "")
                    if cid:
                        collected[cid] = c
            except Exception:
                return
            return
'''),
    ('''        for _ in range(max_scrolls):
            before = len(collected)
            await _douyin_scroll_box(page, _FIND_COMMENT_SCROLL_BOX_JS)''',
     '''        for _ in range(max_scrolls):
            if comment_failure or verified_empty:
                break
            before = len(collected)
            await _douyin_scroll_box(page, _FIND_COMMENT_SCROLL_BOX_JS)'''),
    ('''    if not collected and not error:
        error = "未拦截到评论(可能未登录/评论区未加载/作品无评论)"''',
     '''    if comment_failure:
        return [], comment_failure
    if not collected and not error and not verified_empty:
        error = "未拦截到评论(可能未登录/评论区未加载/作品无评论)"'''),
))

# A lazy comment list can still be outside the viewport when the first
# two scrolls end. Reveal its read-only container once on the exact work.
_dy_path="app/browser/fetcher.py"
_dy_hash,_dy_edits=PATCHES[_dy_path]
PATCHES[_dy_path]=(_dy_hash,_dy_edits+(
    ("""        for _ in range(max_scrolls):
            if comment_failure or verified_empty:
                break
            before = len(collected)
            await _douyin_scroll_box(page, _FIND_COMMENT_SCROLL_BOX_JS)""",
     """        for scroll_index in range(max_scrolls):
            if comment_failure or verified_empty:
                break
            if scroll_index==1 and not collected:
                try:
                    current=urlsplit(page.url)
                    if (current.scheme=="https" and current.netloc in ("www.douyin.com","douyin.com")
                            and current.path.rstrip("/") in (f"/video/{aweme_id}",f"/note/{aweme_id}")):
                        panel=page.locator('[data-e2e="comment-list"],[data-e2e="comment-input"]').first
                        await panel.wait_for(state="attached",timeout=2500)
                        if not (comment_failure or verified_empty or collected) and urlsplit(page.url)==current:
                            await panel.scroll_into_view_if_needed(timeout=1200)
                except Exception:
                    pass
            if comment_failure or verified_empty:
                break
            before = len(collected)
            await _douyin_scroll_box(page, _FIND_COMMENT_SCROLL_BOX_JS)"""),
))

# A response event fires when headers arrive. Keep the tab alive for a
# bounded interval while a matching comment body is still being decoded.
_dy_hash,_dy_edits=PATCHES[_dy_path]
PATCHES[_dy_path]=(_dy_hash,_dy_edits+(
    ('    verified_empty = False\n    comment_failure = ""',
     '    import asyncio\n    pending_comments = set()\n    verified_empty = False\n    comment_failure = ""'),
    ("""                data = await resp.json()
                rows = data.get("comments")
                code = data.get("status_code")""",
     """                task = asyncio.current_task()
                pending_comments.add(task)
                try:
                    data = await resp.json()
                finally:
                    pending_comments.discard(task)
                rows = data.get("comments")
                code = data.get("status_code")"""),
    ("""        try:
            await page.close()
        except Exception:
            pass

    if meta_out is not None and detail_item is not None:""",
     """        try:
            await asyncio.sleep(0)
            if pending_comments:
                await asyncio.wait(tuple(pending_comments), timeout=2)
        finally:
            try:
                await page.close()
            except Exception:
                pass

    if meta_out is not None and detail_item is not None:"""),
))

# The marker on a button and the marker on its decorative icon can both match.
# Only collapse nodes inside the same independently identifiable button.
_SAME_DOUYIN_BUTTON = """(nodes,id)=>{
    if(nodes.length<2 || nodes.length>12)return false;
    const buttons=nodes.filter(node=>node.matches('button,[role=button]'));
    if(buttons.length!==1)return false;
    const button=buttons[0];
    if(button.querySelector('a,button,form,input,textarea,select,[tabindex],[onclick],[disabled],[aria-disabled=true],'
        +'[contenteditable]:not([contenteditable=false]),[role]:not([role=img]):not([role=none]):not([role=presentation])'))return false;
    const scopes=button.querySelectorAll('[data-aweme-id],[data-item-id]');
    if(scopes.length>16 || [...scopes].some(el=>['data-aweme-id','data-item-id'].some(
        key=>el.hasAttribute(key) && el.getAttribute(key)!==id)))return false;
    return nodes.every(node=>node===button || (node.matches('span,i,svg,path') &&
        node.closest('button,[role=button]')===button));
}"""

async def open_douyin_comments(page,work_id,stopped):
    """Open one unambiguous disclosure on the requested detail page only."""
    from urllib.parse import urlsplit
    if not re.fullmatch(r"[0-9]{1,32}",str(work_id)):
        return False
    try:
        current=urlsplit(page.url)
        if (current.scheme!="https" or current.netloc not in ("www.douyin.com","douyin.com")
                or current.path.rstrip("/") not in (f"/video/{work_id}",f"/note/{work_id}") or stopped()):
            return False
        panel=page.locator('[data-e2e="comment-list"]:visible,[data-e2e="comment-item"]:visible,'
                           '[data-e2e="comment-input"]:visible,[data-e2e="login-modal"]:visible,'
                           '[id*="captcha"]:visible,[class*="captcha"]:visible')
        if await panel.count():
            return False
        button=page.locator('[data-e2e="feed-comment-icon"]:visible,[data-e2e="comment-icon"]:visible,'
                            'button[aria-label="查看评论"]:visible,[role="button"][aria-label="展开评论"]:visible')
        # Lazy detail pages can attach their disclosure after the initial
        # settle. Wait once, then re-check both the page and all controls.
        if not await button.count():
            await button.first.wait_for(state="visible",timeout=1500)
        count=await button.count()
        if not count or stopped() or urlsplit(page.url)!=current:
            return False
        if count==1:
            control=button.first
        else:
            if not await button.evaluate_all(_SAME_DOUYIN_BUTTON,str(work_id)):
                return False
            control=button.and_(page.locator('button,[role=button]'))
        safe=await control.evaluate("""(node,id)=>{
            if(node.closest('a,form,input,textarea,[contenteditable=true],[aria-disabled=true],'
                +'[disabled],[aria-expanded=true],[data-e2e="comment-publish"],[data-e2e="recommend-list"]'))return false;
            if(node.querySelector('a,input,textarea,button,[contenteditable=true]'))return false;
            const scope=node.closest('[data-aweme-id],[data-item-id]');
            if(scope && ['data-aweme-id','data-item-id'].some(k=>scope.hasAttribute(k)&&scope.getAttribute(k)!==id))return false;
            const label=[node.innerText,node.title,node.getAttribute('aria-label')].filter(Boolean).join(' ');
            return !/发送|发布|提交|回复|删除|关闭|收起|分享|举报/.test(label);
        }""",str(work_id))
        if safe is not True:
            return False
        if count==1 and await button.count()!=1:
            return False
        if count>1 and not await button.evaluate_all(_SAME_DOUYIN_BUTTON,str(work_id)):
            return False
        if await panel.count() or stopped() or urlsplit(page.url)!=current:
            return False
        await control.click(timeout=1200)
        return True
    except Exception:
        return False


# Keep the previous source stages intact so an installed 745 can upgrade.
_dy_hash,_dy_edits=PATCHES[_dy_path]
DY_COMMENT_EDITS=(
    ("""                if query.get("aweme_id") != [str(aweme_id)]:
                    return""",
     """                work_keys=[query[k] for k in ("aweme_id","item_id") if k in query]
                if not work_keys or any(values!=[str(aweme_id)] for values in work_keys):
                    return"""),
    ("""                    if not isinstance(c, dict) or str(c.get("aweme_id", aweme_id)) != str(aweme_id):
                        continue""",
     """                    if not isinstance(c, dict) or any(str(c[k])!=str(aweme_id)
                            for k in ("aweme_id","item_id") if k in c):
                        continue"""),
    ("""            if scroll_index==1 and not collected:
                try:
                    current=urlsplit(page.url)""",
     """            if scroll_index==0 and not collected and not pending_comments:
                from mediahub.xhs_stats_patch import open_douyin_comments
                await open_douyin_comments(page,aweme_id,lambda:bool(
                    collected or pending_comments or comment_failure or verified_empty))
            if scroll_index==1 and not collected:
                try:
                    current=urlsplit(page.url)"""),
)
# A null list is meaningful only with the same explicit first-page zero
# evidence as an empty list. An omitted field or a partial page still fails.
DY_EMPTY_EDITS=((
    '                rows = data.get("comments")\n                code = data.get("status_code")',
    '''                rows = data.get("comments")
                if ("comments" in data and rows is None and query.get("cursor",["0"])==["0"]
                        and all(type(data.get(k)) in (int,str) and data[k] in (0,"0")
                                for k in ("total","has_more"))):
                    rows = []
                code = data.get("status_code")''',
),)
# Retain only bounded outcomes from the official work-scoped comment reader.
# More specific observations take precedence irrespective of callback order.
DOUYIN_COMMENT_FAILURES = {
    "no_response":"作品页未观察到可识别的评论列表响应",
    "body_pending":"已收到评论响应头，正文未在等待时间内读完",
    "scope_mismatch":"评论响应未能核对为当前作品",
    "http_error":"评论接口返回非成功 HTTP 状态",
    "decode_failed":"评论列表响应无法解码",
    "shape_invalid":"评论响应缺少有效的状态、列表或评论标识",
    "business_rejected":"评论接口返回非成功业务状态",
    "unverified_empty":"评论列表为空，未确认首屏总数和剩余页均为零",
}

class DouyinCommentReceipt:
    def __init__(self,work_id,collected):
        self.work_id=str(work_id)
        self.collected=collected
        self.issues={"no_response"}
        self.verified_empty=False
        self.restriction=""

    async def observe(self,resp,endpoint,pending):
        import asyncio
        from urllib.parse import parse_qs,urlsplit
        try:
            url=urlsplit(resp.url)
            if (url.scheme!="https" or url.netloc not in ("www.douyin.com","douyin.com")
                    or url.path.rstrip("/")!="/"+endpoint):
                return
        except (TypeError,ValueError):
            return
        try:
            query=parse_qs(url.query,keep_blank_values=True,max_num_fields=256)
        except ValueError:
            self.issues.add("scope_mismatch")
            return
        keys=("aweme_id","item_id")
        targets=[query[key] for key in keys if key in query]
        if not targets or any(values!=[self.work_id] for values in targets):
            self.issues.add("scope_mismatch")
            return
        if resp.status in (401,403,429):
            self.restriction=("logged_out:" if resp.status==401 else "risk_http:")+"抖音评论接口受限"
            return
        if resp.status!=200:
            self.issues.add("http_error")
            return
        task=asyncio.current_task()
        pending.add(task)
        self.issues.add("body_pending")
        try:
            data=await resp.json()
        except Exception:
            self.issues.add("decode_failed")
            return
        finally:
            pending.discard(task)
        if not isinstance(data,dict) or type(data.get("status_code")) not in (int,str):
            self.issues.add("shape_invalid")
            return
        if data["status_code"] not in (0,"0"):
            self.issues.add("business_rejected")
            return
        if any(str(data[k])!=self.work_id for k in keys if k in data):
            self.issues.add("scope_mismatch")
            return
        rows=data.get("comments")
        if "comments" not in data or (rows is not None and not isinstance(rows,list)):
            self.issues.add("shape_invalid")
            return
        if not rows:
            if (query.get("cursor",["0"])==["0"] and all(
                    type(data.get(k)) in (int,str) and data[k] in (0,"0") for k in ("total","has_more"))):
                self.verified_empty=True
            else:
                self.issues.add("unverified_empty")
            return
        for row in rows:
            if not isinstance(row,dict):
                self.issues.add("shape_invalid")
            elif any(str(row[k])!=self.work_id for k in keys if k in row):
                self.issues.add("scope_mismatch")
            elif cid:=str(row.get("cid") or ""):
                self.collected[cid]=row
            else:
                self.issues.add("shape_invalid")

    def error(self):
        reason=next(code for code in reversed(DOUYIN_COMMENT_FAILURES) if code in self.issues)
        return "未拦截到评论("+reason+")"

# Keep the previous deployed handler as a reversible stage for installed copies.
_dy_previous=_dy_edits+DY_COMMENT_EDITS+DY_EMPTY_EDITS
_dy_response=_dy_previous[0][1]
for _before,_after in _dy_previous[1:]:
    _dy_response=_dy_response.replace(_before,_after)
DY_RECEIPT_EDITS=((
    _dy_response,
    '''    import asyncio
    from mediahub.xhs_stats_patch import DouyinCommentReceipt
    pending_comments = set()
    verified_empty = False
    comment_failure = ""
    receipt = DouyinCommentReceipt(aweme_id, collected)

    async def on_response(resp):
        nonlocal detail_item, verified_empty, comment_failure
        url = resp.url or ""
        if COMMENT_API in url:
            await receipt.observe(resp, COMMENT_API, pending_comments)
            verified_empty = receipt.verified_empty
            comment_failure = receipt.restriction
            return
''',
),(
    '    if not collected and not error and not verified_empty:\n        error = "未拦截到评论(可能未登录/评论区未加载/作品无评论)"',
    '    if not collected and not error and not verified_empty:\n        error = receipt.error()',
))
PATCHES[_dy_path]=(_dy_hash,_dy_previous+DY_RECEIPT_EDITS)


# Keep these edits last so both published and unpatched CreatorHub files upgrade.
WORK_TIMING_EDITS = {"app/api/account_works.py": (
    ('''    async def _execute_sync() -> dict:
        items, err = await app_runtime.engine.guarded_read_pair(''',
     '''    from mediahub.work_timing import epoch_ms, track_verified_page
    work_stages = {}

    async def _execute_sync() -> dict:
        reader = track_verified_page(_fetch, work_stages) if platform == "kuaishou" else _fetch
        items, err = await app_runtime.engine.guarded_read_pair('''),
    ('''            _fetch, empty_result=[])
        if err.startswith("risk_deferred:"):''',
     '''            reader, empty_result=[])
        if items or err == "empty_confirmed":
            work_stages["reader_result_ms"] = epoch_ms()
        if err.startswith("risk_deferred:"):'''),
    ('            return {"ok": True, "fetched": 0, "added": 0, "empty": True,',
     '            return {"ok": True, "fetched": 0, "added": 0, "empty": True, **work_stages,'),
    ('''            s.commit()
        if platform == "xhs" and xhs_metric_observations:''',
     '''            s.commit()
            work_stages["source_db_committed_ms"] = epoch_ms()
        if platform == "xhs" and xhs_metric_observations:'''),
    ('        return {"ok": True, "fetched": len(items), "added": added,',
     '        return {"ok": True, "fetched": len(items), "added": added, **work_stages,'),
    ('''                percent=None,
                cancelable=False,
            )
            raise
        except HTTPException as exc:''',
     '''                percent=None,
                cancelable=False,
                extra={"account_id": account_id, "result": work_stages.copy()},
            )
            raise
        except HTTPException as exc:'''),
    ('''                extra={"account_id": account_id},
            )
        except Exception as exc:''',
     '''                extra={"account_id": account_id, "result": work_stages.copy()},
            )
        except Exception as exc:'''),
    ('''                extra={"account_id": account_id},
            )

    bg_task = asyncio.create_task(_bg_works_sync())''',
     '''                extra={"account_id": account_id, "result": work_stages.copy()},
            )

    bg_task = asyncio.create_task(_bg_works_sync())'''),
)}


# Append reversible stages so a previously patched install can upgrade in place.
COMMENT_PAGE_EDITS = {
    "app/engine/work_sync.py": (
        ('                        client = DouyinClient(\n                            cookie, ua,',
         '''                        from mediahub.douyin_comment_read import OwnWorkPages
                        class OwnClient(OwnWorkPages, DouyinClient):
                            pass
                        client = OwnClient(
                            cookie, ua,'''),
        ('''                                raw = await client.fetch_all_comments(item_id)
                            api_error = client.last_error or ""''',
         '''                                raw, api_error = await client.read_work(item_id)'''),
        ('''                    if not api_error:
                        source = "api"
                    elif mode == "api":''',
         '''                    if raw and api_error:
                        source = "api"
                        partial = True
                        error = "douyin_api_comments:" + api_error
                    elif not api_error:
                        source = "api"
                    elif mode == "api" or api_error.startswith((
                            "risk", "logged_out", "verification", "http_401",
                            "scope_mismatch", "business_rejected")):'''),
        ('                if mode == "browser" or (mode == "hybrid" and api_error):',
         '                if mode == "browser" or (mode == "hybrid" and api_error and not partial):'),
        ('        return {"ok": not error or added > 0, "fetched": len(fresh),',
         '''        complete = not (platform == "douyin" and partial)
        return {"ok": complete and (not error or added > 0), "fetched": len(fresh),'''),
    ),
    "app/api/account_works.py": (
        ('''        if not res.get("ok") and not res.get("added"):
            raise HTTPException(400, f"抓评论失败:''',
         '''        if platform == "douyin" and res.get("partial") is True:
            return res
        if not res.get("ok") and not res.get("added"):
            raise HTTPException(400, f"抓评论失败:'''),
    ),
}


KS_COVERAGE_EDITS = {
    "app/engine/work_sync.py": (
        ('''            direct_environment = douyin_client_environment(acc)
            known = set(s.exec(select(CommentRecord.comment_id).where(''',
         '''            direct_environment = douyin_client_environment(acc)
            if platform == "kuaishou":
                ks_uid = acc.sec_uid or ""
                ks_revision = acc.login_revision
            known = set(s.exec(select(CommentRecord.comment_id).where('''),
        ('''            elif platform == "kuaishou":
                source = configured_mode = "browser"
                raw, err = await fetch_ks_comments(
                    self.browser, identity, item_id, known,
                    max_scrolls=self.cfg.engine.comment_max_scrolls,
                    block_media=self.cfg.engine.block_media_resources)
                error = err or ""
                fresh = [c for c in (parse_ks_comment(rc) for rc in flatten_ks_comments(raw))
                         if c and c["comment_id"] not in known]''',
         '''            elif platform == "kuaishou":
                from mediahub.ks_creator_works import read_creator_works
                source = configured_mode = "creator"
                if getattr(identity, "account_id", None) != account_id:
                    return {"ok": False, "error": "ks_comments_scope"}
                fresh, error = await read_creator_works(self.browser, identity, ks_uid, comment_item=item_id)
                partial = bool(fresh and error)'''),
        ('''        with get_session() as s:
            for c in fresh:
                cid = c.get("comment_id")''',
         '''        with get_session() as s:
            if platform == "kuaishou" and fresh:
                from app.models import AccountWork
                current = s.get(DouyinAccount, account_id)
                owners = s.exec(select(AccountWork.account_id).where(
                    AccountWork.platform == platform, AccountWork.item_id == item_id)).all()
                if (not current or current.platform != platform or current.status != "active"
                        or current.login_revision != ks_revision or (current.sec_uid or "") != ks_uid
                        or list(owners) != [account_id]):
                    return {"ok": False, "error": "ks_comments_scope"}
            for c in fresh:
                cid = c.get("comment_id")'''),
        ('''                if exists:
                    continue
                s.add(CommentRecord(platform=platform, watch_id=0, aweme_id=item_id, **c))''',
         '''                if exists:
                    if platform == "kuaishou" and (not (exists.text or "").strip() or not exists.create_time):
                        exists.text = (exists.text if (exists.text or "").strip() else c["text"])
                        exists.create_time = exists.create_time or c["create_time"]
                        exists.user_nickname = exists.user_nickname or c["user_nickname"]
                        exists.reply_to = exists.reply_to or c["reply_to"]
                        s.add(exists)
                        added += 1
                    continue
                s.add(CommentRecord(platform=platform, watch_id=0, aweme_id=item_id, **c))'''),
        ('        complete = not (platform == "douyin" and partial)',
         '        complete = not (platform in ("douyin", "kuaishou") and partial)'),
    ),
    "app/api/account_works.py": (
        ('''                    for k, v in w.items():
                        # XHS public note cards''',
         '''                    # One timestamp covers every metric. Preserve the whole
                    # previous sample if this partial result omits a known value.
                    metric_keys = ("play_count", "like_count", "comment_count", "share_count", "collect_count")
                    preserve_sample = work_stages.get("ks_omitted_rows") and any(
                        key not in w and (getattr(existing, key, 0) or 0) > 0 for key in metric_keys)
                    for k, v in w.items():
                        if preserve_sample and k in metric_keys:
                            continue
                        # XHS public note cards'''),
        ('''                    existing.fetched_at = now
                    s.add(existing)''',
         '''                    if not preserve_sample:
                        existing.fetched_at = now
                    s.add(existing)'''),
        ('''            if acc_row is not None:
                all_works = s.exec(''',
         '''            if acc_row is not None and not work_stages.get("ks_omitted_rows"):
                all_works = s.exec('''),
        ('''                st = "completed"
                phase = "done"
                err_msg = ""
            progress_hub.upsert(''',
         '''                st = "completed"
                phase = "done"
                err_msg = ""
                if res.get("ks_omitted_rows"):
                    label = f"部分快手作品已同步 · 读取 {res['fetched']} 条，另有 {res['ks_omitted_rows']} 行未写入"
            progress_hub.upsert('''),
        # Keep the reversible 788 replacements above intact. A sparse
        # response can refresh one metric without re-dating unrelated ones.
        ('''        added = 0
        with get_session() as s:
            for w in items:''',
         '''        added = 0
        ks_partial_samples = []
        with get_session() as s:
            for w in items:'''),
        ('''                    if not preserve_sample:
                        existing.fetched_at = now''',
         '''                    if not preserve_sample:
                        existing.fetched_at = now
                    elif platform == "kuaishou":
                        ks_partial_samples.append(w)'''),
        ('''            work_stages["source_db_committed_ms"] = epoch_ms()
        if platform == "xhs" and xhs_metric_observations:''',
         '''            work_stages["source_db_committed_ms"] = epoch_ms()
        if ks_partial_samples:
            from mediahub.xhs_stats_patch import save_ks_partial
            work_stages["ks_metric_rows"] = save_ks_partial(account_id, now, ks_partial_samples)
        if platform == "xhs" and xhs_metric_observations:'''),
        ('''        reader = track_verified_page(_fetch, work_stages) if platform == "kuaishou" else _fetch''',
         '''        ks_publications = {}
        reader = track_verified_page(_fetch, work_stages, ks_publications) if platform == "kuaishou" else _fetch'''),
        ('''        if not items and err == "empty_confirmed":
            if platform == "tiktok"''',
         '''        if not items and err == "empty_confirmed":
            if ks_publications:
                from mediahub.work_timing import save_creator_publications
                save_creator_publications(account_id, ks_publications)
            if platform == "tiktok"'''),
        ('''        if ks_partial_samples:
            from mediahub.xhs_stats_patch import save_ks_partial''',
         '''        if ks_publications:
            from mediahub.work_timing import save_creator_publications
            save_creator_publications(account_id, ks_publications)
        if ks_partial_samples:
            from mediahub.xhs_stats_patch import save_ks_partial'''),
        ('''                    preserve_sample = work_stages.get("ks_omitted_rows") and any(
                        key not in w and (getattr(existing, key, 0) or 0) > 0 for key in metric_keys)''',
         '''                    preserve_sample = platform == "kuaishou" and any(
                        key not in w and (getattr(existing, key, 0) or 0) > 0 for key in metric_keys)'''),
        # A caller on a newer workbench gets a 404 on an older bridge.
        # Also reject a partially applied patch before any browser read.
        ('''@router.post("/api/account-works/{work_id}/comments/sync")
async def sync_work_comments(work_id: int, async_mode: bool = False):''',
         '''@router.post("/api/account-works/{work_id}/creator-comments/sync")
async def sync_creator_comments(work_id: int):
    reader = getattr(app_runtime.engine, "_sync_work_comments_locked", None)
    if "read_creator_works" not in getattr(getattr(reader, "__code__", None), "co_names", ()):
        raise HTTPException(503, "快手创作者评论读取未就绪")
    with get_session() as s:
        work = s.get(AccountWork, work_id)
        if not work or work.platform != "kuaishou":
            raise HTTPException(404, "作品不存在")
    return await sync_work_comments(work_id)


@router.post("/api/account-works/{work_id}/comments/sync")
async def sync_work_comments(work_id: int, async_mode: bool = False):'''),
        ('''        if platform == "douyin" and res.get("partial") is True:
            return res''',
         '''        if platform in ("douyin", "kuaishou") and res.get("partial") is True:
            return res'''),
    ),
}


# Appended to allow an exact upgrade from the 791 installed native patch.
DY_REPAIR_EDITS = {
    "app/engine/work_sync.py": (
        ('''            known = set(s.exec(select(CommentRecord.comment_id).where(
                CommentRecord.watch_id == 0,
                CommentRecord.platform == platform,
                CommentRecord.aweme_id == item_id)).all())''',
         '''            known_query = select(CommentRecord.comment_id).where(
                CommentRecord.watch_id == 0,
                CommentRecord.platform == platform,
                CommentRecord.aweme_id == item_id)
            dy_revision = (acc.login_revision, acc.sec_uid or "") if platform == "douyin" else None
            repairable = set()
            if dy_revision is not None and dy_transport["effective_mode"] in ("api", "hybrid"):
                repairable = set(s.exec(known_query.where(
                    (CommentRecord.text == "") | (CommentRecord.create_time == 0))).all())
            known = set(s.exec(known_query).all())'''),
        ('''                fresh = [c for c in (parse_comment(rc) for rc in raw)
                         if c and c["comment_id"] not in known]''',
         '''                eligible = known - repairable if source == "api" and known else known
                fresh = [c for c in (parse_comment(rc) for rc in raw)
                         if c and c["comment_id"] not in eligible]'''),
        ('''        added = 0
        with get_session() as s:
            if platform == "kuaishou" and fresh:''',
         '''        added = repaired = 0
        with get_session() as s:
            if dy_revision is not None and source == "api" and fresh:
                from app.models import AccountWork
                current = s.get(DouyinAccount, account_id)
                owners = s.exec(select(AccountWork.account_id).where(
                    AccountWork.platform == platform, AccountWork.item_id == item_id)).all()
                if (not current or current.platform != platform or current.status != "active" or
                        (current.login_revision, current.sec_uid or "") != dy_revision or list(owners) != [account_id]):
                    return {"ok": False, "error": "douyin_comments_scope"}
            if platform == "kuaishou" and fresh:'''),
        ('''                if exists:
                    if platform == "kuaishou" and (not (exists.text or "").strip() or not exists.create_time):''',
         '''                if cid in repairable:
                    # A row removed during the read must not be re-created.
                    if exists and source == "api":
                        from mediahub.douyin_comment_read import fill_missing_comment
                        if fill_missing_comment(exists, c):
                            s.add(exists)
                            repaired += 1
                    continue
                if exists:
                    if platform == "kuaishou" and (not (exists.text or "").strip() or not exists.create_time):'''),
        ('''        return {"ok": complete and (not error or added > 0), "fetched": len(fresh),''',
         '''        return {"ok": complete and (not error or added > 0), "fetched": len(fresh),
                **({"repaired": repaired} if repaired else {}),'''),
    ),
}


# Keep the 823 output reversible. Only the official, work-scoped browser
# reader may re-observe and fill a Channels comment. Never treat it as new.
CHANNELS_REPAIR_EDITS = {
    "app/engine/work_sync.py": (
        ('''            known = set(s.exec(known_query).all())''',
         '''            channels_revision = None
            if platform == "shipinhao":
                channels_revision = (acc.login_revision, acc.sec_uid or "")
                repairable = set(s.exec(known_query.where(
                    (CommentRecord.user_nickname == "") | (CommentRecord.create_time == 0))).all())
            known = set(s.exec(known_query).all())'''),
        ('''                    raw, err = await fetch_channels_comments(
                        self.browser, identity, item_id, known,''',
         '''                    if getattr(identity, "account_id", None) != account_id:
                        return {"ok": False, "error": "channels_comments_scope"}
                    eligible = known - repairable
                    raw, err = await fetch_channels_comments(
                        self.browser, identity, item_id, eligible,'''),
        ('''                                         for rc in flatten_channels_comments(raw))
                             if c and c["comment_id"] not in known]''',
         '''                                         for rc in flatten_channels_comments(raw))
                             if c and c["comment_id"] not in eligible and not error]'''),
        ('''            if dy_revision is not None and source == "api" and fresh:''',
         '''            if channels_revision is not None and source in ("browser", "browser_fallback") and fresh:
                from app.models import AccountWork
                current = s.get(DouyinAccount, account_id)
                owners = s.exec(select(AccountWork.account_id).where(
                    AccountWork.platform == platform, AccountWork.item_id == item_id)).all()
                if (not current or current.platform != platform or current.status != "active" or
                        (current.login_revision, current.sec_uid or "") != channels_revision or list(owners) != [account_id]):
                    return {"ok": False, "error": "channels_comments_scope"}
            if dy_revision is not None and source == "api" and fresh:'''),
        ('''                    if exists and source == "api":
                        from mediahub.douyin_comment_read import fill_missing_comment''',
         '''                    if exists and platform == "shipinhao" and source in ("browser", "browser_fallback"):
                        from mediahub.channels_comment_patch import fill_channel_metadata
                        if fill_channel_metadata(exists, c):
                            s.add(exists)
                            repaired += 1
                    elif exists and source == "api":
                        from mediahub.douyin_comment_read import fill_missing_comment'''),
    ),
}


# Append after the account-revision checks so upgrades from existing
# installs can undo every earlier stage before source verification.
DY_DELETION_EDITS = {
    "app/engine/work_sync.py": (
        ('''                eligible = known - repairable if source == "api" and known else known''',
         '''                deleted = getattr(client, "deleted", {}) if source == "api" and not api_error else {}
                eligible = known - repairable if source == "api" and known else known'''),
        ('''            if dy_revision is not None and source == "api" and fresh:''',
         '''            if dy_revision is not None and source == "api" and (fresh or deleted):'''),
        ('''                    return {"ok": False, "error": "douyin_comments_scope"}''',
         '''                    return {"ok": False, "error": "douyin_comments_scope"}
                matched = known.intersection(deleted)
                if matched:
                    from mediahub.douyin_comment_read import save_deleted_comments
                    existing = s.exec(select(CommentRecord).where(
                        CommentRecord.watch_id == 0,
                        CommentRecord.platform == platform,
                        CommentRecord.aweme_id == item_id,
                        CommentRecord.comment_id.in_(matched))).all()
                    save_deleted_comments(account_id, item_id, deleted, existing)'''),
    ),
}


DY_REPLY_EDITS = {"app/engine/work_sync.py":((
    "                                raw, api_error = await client.read_work(item_id)",
    """                                client.reply_scope = (account_id, dy_revision[0])
                                client.known_comments = known - repairable
                                raw, api_error = await client.read_work(item_id)"""),)}


CHANNEL_PUBLICATION_EDITS = {"app/browser/hub_works.py":((
    "def _norm_channels_work(it: dict) -> Optional[dict]:",
    """def _norm_channels_work(it: dict) -> Optional[dict]:
    from mediahub.channels_publication import normalize
    return normalize(it, _channels_work_fields(it))


def _channels_work_fields(it: dict) -> Optional[dict]:"""),)}


def all_edits(relative, expected=None):
    base = PATCHES[relative][1]
    from .ks_work_feed import EDITS as KS_OWN_WORK_EDITS
    return base + UPGRADE_EDITS.get(relative, ()) + tuple(RECOVERY_EDITS.get(relative, ())) + tuple(NATIVE_EDITS.get(relative, ())) + tuple(TRAFFIC_EDITS.get(relative, ())) + tuple(KS_EDITS.get(relative, ())) + tuple(DIRECT_CREATOR_EDITS.get(relative, ())) + tuple(DETAIL_CREATOR_EDITS.get(relative, ())) + tuple(OWN_COMMENT_EDITS.get(relative, ())) + tuple(PASSIVE_DETAIL_EDITS.get(relative, ())) + tuple(OBSERVATION_SAVE_EDITS.get(relative, ())) + tuple(MANAGER_TRAFFIC_EDITS.get(relative, ())) + tuple(KS_OWN_WORK_EDITS.get(relative, ())) + WORK_TIMING_EDITS.get(relative, ()) + COMMENT_PAGE_EDITS.get(relative, ()) + KS_COVERAGE_EDITS.get(relative, ()) + DY_REPAIR_EDITS.get(relative, ()) + CHANNELS_REPAIR_EDITS.get(relative, ()) + DY_DELETION_EDITS.get(relative, ()) + CHANNEL_PUBLICATION_EDITS.get(relative, ()) + DY_REPLY_EDITS.get(relative, ())



def transform(relative: str, raw: bytes, *, expected=None):
    entry = PATCHES.get(relative)
    if entry is None:
        return None, "unknown_file"
    expected = expected or entry[0]
    edits = all_edits(relative, expected)
    lf = raw.replace(b"\r\n", b"\n")
    canonical = lf
    # Reverse only exact known replacements; verify the original blob before
    # accepting either the previous or current patched file.
    for before, after in reversed(edits):
        a, b = before.encode(), after.encode()
        if canonical.count(b) == 1:
            canonical = canonical.replace(b, a, 1)
    if blob_sha(canonical) != expected:
        return None, "skipped_unrecognized_source"
    changed = canonical
    for before, after in edits:
        a, b = before.encode(), after.encode()
        if changed.count(a) != 1:
            return None, "skipped_unrecognized_source"
        changed = changed.replace(a, b, 1)
    if changed == lf:
        return None, "already_fixed"
    if b"\r\n" in raw:
        changed = changed.replace(b"\n", b"\r\n")
    compile(changed, relative, "exec")
    return changed, "applied"


def repair_xhs_stats(source: Path) -> dict[str, str]:
    results = {}
    for relative in PATCHES:
        target = source_file(source, relative)
        if target is None:
            results[relative] = "skipped_missing_or_unsafe"
            continue
        raw = target.read_bytes()
        changed, status = transform(relative, raw)
        if changed is not None:
            status = replace_source(target, raw, changed)
        results[relative] = status
    return results


def _xhs_metric_count(value):
    """Bounded counts: invalid, negative and non-finite values remain unknown."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    text = str(value).strip().replace(",", "")
    if len(text) > 32 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:万|亿|[wW]|千)?\+?", text):
        return None
    text = text.removesuffix("+")
    units = {"万":10000,"亿":100000000,"w":10000,"W":10000,"千":1000}
    multiplier = units.get(text[-1], 1)
    if text[-1] in units:
        text = text[:-1]
    try:
        number = Decimal(text) * multiplier
        if not number.is_finite() or not 0 <= number <= 2**63-1:
            return None
        return int(number)
    except (InvalidOperation, ValueError, OverflowError):
        return None


# Explicit playback fields are independent of read/view and exposure.
READ_KEYS = ("readCount","read_count","viewCount","view_count","views",
             "readNum","read_num","viewNum","view_num","watchCount","watch_count","watchNum","watch_num")
PLAY_KEYS = ("videoPlayCount","video_play_count","playCount","play_count",
             "videoPlayNum","video_play_num","playNum","play_num",
             "videoPlayCnt","video_play_cnt","playCnt","play_cnt")
IMPRESSION_KEYS = ("impression","impressions","impressionCount","impression_count",
                   "exposureCount","exposure_count","exposureNum","exposure_num","impressionNum","impression_num","impl_count")


def note_scopes(note):
    if not isinstance(note,dict):
        return []
    scopes=[note]
    for key in ("note","noteInfo","note_info","noteCard","note_card"):
        child=note.get(key)
        if isinstance(child,dict):
            scopes.append(child)
    for node in list(scopes):
        for key in ("stat","stats","statistics","metrics","interactInfo","interact_info","statInfo","stat_info","dataInfo","data_info","noteStats","note_stats","noteData","note_data"):
            if isinstance(node.get(key),dict):
                scopes.append(node[key])
    return scopes

def note_id(note):
    for node in note_scopes(note):
        for key in ("noteId","note_id","id"):
            value=node.get(key)
            if isinstance(value,str) and 0<len(value.strip())<=128:
                return value.strip()
    return ""

def creator_note_rows(data, *, include_empty=False):
    # Only known list containers from the authenticated creator response.
    if isinstance(data,list):
        yield data
        return
    if not isinstance(data,dict):
        return
    # Only traverse known pagination/envelope objects, at bounded depth.
    pending=[(data,0)]
    while pending:
        node,depth=pending.pop(0)
        if not isinstance(node,dict):
            continue
        for key in ("notes","note_infos","noteList","note_list","list","items","noteInfos","records"):
            rows=node.get(key)
            if isinstance(rows,list) and (rows or include_empty):
                yield rows
        if depth<3:
            for key in ("data","result","pageData","page_data","pageInfo","page_info"):
                child=node.get(key)
                if isinstance(child,dict):
                    pending.append((child,depth+1))

def creator_work(note):
    ident=note_id(note)
    if not ident:
        return None
    scopes=note_scopes(note)
    def first(*keys):
        for scope in scopes:
            for key in keys:
                value=scope.get(key)
                if value is not None and value!="":
                    return value
        return None
    # Omit unknown fields rather than overwriting previously collected values.
    work={"item_id":ident}
    for field,keys in (("desc",("title","display_title","desc")),("status",("status_desc","statusDesc","auditStatusDesc"))):
        value=first(*keys)
        if isinstance(value,str) and value.strip():
            work[field]=value[:500]
    for field,keys in (("like_count",("likes","likeCount","liked_count","like_count")),
                       ("comment_count",("comments_count","commentCount","comment_count")),
                       ("collect_count",("collected_count","collectCount","collect_count")),
                       ("share_count",("shared_count","shareCount","share_count"))):
        # An unavailable placeholder at the outer scope must not mask
        # an explicit count in the authenticated nested note/stat scope.
        value=next((count for scope in scopes for key in keys
                    if (count:=_xhs_metric_count(scope.get(key))) is not None),None)
        if value is not None:
            work[field]=value
    stamp=_xhs_metric_count(first("createTime","create_time","publishTime","postTime","post_time","time"))
    if stamp:
        work["create_time"]=stamp//1000 if stamp>10**12 else stamp
    kind=first("type","noteType","note_type")
    if isinstance(kind,str):
        kind=kind.lower()
    if kind in ("video","normal","image","images"):
        work["media_type"]="video" if kind=="video" else "images"
    return work

def note_metrics(note):
    result = {}
    scopes=note_scopes(note)
    if isinstance(note,dict) and isinstance(note.get("_mediahub_creator_counts"),dict):
        scopes.insert(0,note["_mediahub_creator_counts"])
    for metric, keys in (("reads", READ_KEYS), ("plays", PLAY_KEYS), ("impressions", IMPRESSION_KEYS)):
        for scope in scopes:
            if not isinstance(scope, dict):
                continue
            for key in keys:
                count = _xhs_metric_count(scope.get(key))
                if count is not None:
                    result[metric] = count
                    break
            if metric in result:
                break
    # A video subobject may carry its own media ID. Only read explicit
    # playback fields here, never that ID, duration, progress or a view proxy.
    if "plays" not in result:
        for scope in scopes:
            for field in ("video","videoInfo","video_info","videoStats","video_stats"):
                video=scope.get(field)
                if isinstance(video,dict):
                    for key in PLAY_KEYS:
                        count=_xhs_metric_count(video.get(key))
                        if count is not None:
                            result["plays"]=count
                            return result
    return result


CREATOR_DETAIL_PATHS = frozenset((
    "/api/galaxy/creator/home/latest_note_data",
    "/api/galaxy/creator/datacenter/note/base",
))


def is_creator_detail_response(url):
    from urllib.parse import urlsplit
    try:
        parts=urlsplit(url)
        return parts.scheme=="https" and parts.netloc=="creator.xiaohongshu.com" and parts.path in CREATOR_DETAIL_PATHS
    except (ValueError,TypeError):
        return False

def remember_creator_detail(details,url,payload):
    note=creator_detail_note(url,payload)
    if note is not None and (note["id"] in details or len(details)<200):
        details[note["id"]]=merge_creator_note(details.get(note["id"]),note)

def merge_creator_details(collected,details):
    for ident in collected.keys() & details.keys():
        detail=details[ident]
        current=collected[ident]
        collected[ident]=merge_creator_note(current,{k:v for k,v in detail.items()
            if k.startswith("_mediahub_") or k in ("like_count","comment_count","collect_count","share_count") or not current.get(k)})

def creator_detail_note(url, payload, expected_id=None):
    """Recognize the observed noteInfo envelope; never infer series totals."""
    from urllib.parse import urlsplit,parse_qs
    try:
        parts=urlsplit(url)
        if parts.scheme!="https" or parts.netloc!="creator.xiaohongshu.com" or parts.path not in CREATOR_DETAIL_PATHS:
            return None
        if not isinstance(payload,dict) or payload.get("success") is not True or type(payload.get("code")) is not int or payload["code"]!=0:
            return None
        data=payload.get("data")
        if not isinstance(data,dict):
            return None
        info=data.get("note_info") or data.get("noteInfo")
        if not isinstance(info,dict):
            return None
        result=data.get("result")
        if isinstance(result,dict) and (result.get("success") is False or result.get("code",0)!=0):
            return None
        ident=note_id(info)
        if not re.fullmatch(r"[0-9a-fA-F]{24}",ident) or (expected_id is not None and ident!=expected_id):
            return None
        if parts.path.endswith("/note/base") and parse_qs(parts.query).get("note_id")!=[ident]:
            return None
        # Allowlisted metadata only; do not retain token, link, cover or series.
        note={k:info[k] for k in ("title","desc","postTime","post_time","type") if k in info}
        note["id"]=ident
        # The supplied native datacenter response uses lifetime totals at
        # data.view_count and data.impl_count, not hour/day trend arrays.
        # Prefer the top-level totals and retain the nested fallback.
        values=note_metrics({"noteInfo":info})
        values.update(note_metrics(data))
        exposure=_xhs_metric_count(data.get("impl_count"))
        if exposure is not None:
            values["impressions"]=exposure
        for field in ("like_count","comment_count","collect_count","share_count"):
            count=_xhs_metric_count(data.get(field))
            if count is None:
                count=_xhs_metric_count(info.get(field))
            if count is not None:
                note[field]=count
        note["_mediahub_creator_counts"]={
            {"reads":"readCount","plays":"playCount","impressions":"impressionCount"}[k]:v for k,v in values.items()
        }
        note["_mediahub_detail_status"]=("explicit_counts" if values else
            "empty_series" if data.get("viewData")==[] and data.get("fansData")==[] else "unmapped_series")
        return note
    except (ValueError,TypeError):
        return None


# Keep bounded, account-scoped attempt history separate from real metrics.
# An empty or failed detail response must not monopolize the single read slot.
_DETAIL_ATTEMPTS = OrderedDict()
_MAX_DETAIL_ATTEMPTS = 4096


def persist_detail_attempt(account_id, ident, stamp, destination=None):
    """Local scheduling metadata only; never store an attempted read as a metric."""
    from contextlib import closing
    try:
        from .metrics import Store
        from .upstream import DEFAULT_STORE
        store=Store(destination or DEFAULT_STORE)
        with closing(store.connect()) as db,db:
            db.execute("""CREATE TABLE IF NOT EXISTS xhs_detail_attempt(
                account_id TEXT NOT NULL,item_id TEXT NOT NULL,attempted_at TEXT NOT NULL,
                PRIMARY KEY(account_id,item_id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS xhs_detail_attempt_order
                ON xhs_detail_attempt(attempted_at DESC)""")
            db.execute("""INSERT INTO xhs_detail_attempt VALUES (?,?,?)
                ON CONFLICT(account_id,item_id) DO UPDATE SET
                attempted_at=max(attempted_at,excluded.attempted_at)""",
                (str(account_id),ident,stamp))
            db.execute("""DELETE FROM xhs_detail_attempt WHERE rowid IN (
                SELECT rowid FROM xhs_detail_attempt
                ORDER BY attempted_at DESC,rowid DESC LIMIT -1 OFFSET ?)""",
                (_MAX_DETAIL_ATTEMPTS,))
    except Exception:
        # The bounded in-memory rotation remains usable if the store is unavailable.
        pass


def remember_detail_attempt(account_id, ident, *, persist=False, destination=None):
    if account_id is None:
        return
    key=(str(account_id),ident)
    stamp=datetime.now(timezone.utc).isoformat(timespec="microseconds")
    _DETAIL_ATTEMPTS[key]=stamp
    _DETAIL_ATTEMPTS.move_to_end(key)
    while len(_DETAIL_ATTEMPTS)>_MAX_DETAIL_ATTEMPTS:
        _DETAIL_ATTEMPTS.popitem(last=False)
    if persist:
        persist_detail_attempt(account_id,ident,stamp,destination)


def detail_candidates(collected,account_id=None,destination=None):
    """Prefer never-observed notes, then oldest observations for this account.
    No per-note network requests are made while selecting candidates.
    """
    from contextlib import closing
    candidates=[key for key in collected if isinstance(key,str) and re.fullmatch(r"[0-9a-fA-F]{24}",key)]
    if account_id is None:
        return [key for key in candidates if not ({"plays","reads"} & note_metrics(collected[key]).keys())]
    last={}
    attempts={}
    try:
        from .metrics import Store
        from .upstream import DEFAULT_STORE
        store=Store(destination or DEFAULT_STORE)
        with closing(store.connect()) as db:
            last=dict(db.execute("""SELECT item_id,MAX(observed_at) FROM observation
                WHERE platform='xhs' AND account_id=? AND metric IN ('reads','plays')
                AND value IS NOT NULL GROUP BY item_id""",(str(account_id),)))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='xhs_detail_attempt'").fetchone():
                attempts=dict(db.execute("""SELECT item_id,attempted_at FROM xhs_detail_attempt
                    WHERE account_id=?""",(str(account_id),)))
    except Exception:
        pass
    def priority(key):
        observed=last.get(key,"")
        attempted=_DETAIL_ATTEMPTS.get((str(account_id),key),"")
        return (bool({"plays","reads"} & note_metrics(collected[key]).keys()),
                max(observed,attempted,attempts.get(key,"")),key)
    return sorted(candidates,key=priority)


async def probe_creator_note_detail(page, collected, *, account_id=None, diagnostics=None):
    """One optional read inside the existing authorized creator collection.
    Rotate by stored coverage, never repeatedly prioritize the same note.
    """
    diagnostics=diagnostics if diagnostics is not None else {}
    try:
        if not is_creator_manager(page):
            return ""
        ident=next(iter(detail_candidates(collected,account_id)),None)
        if ident is None:
            return ""
        remember_detail_attempt(account_id,ident,persist=True)
        url="https://creator.xiaohongshu.com/api/galaxy/creator/datacenter/note/base?note_id="+ident
        result=await page.evaluate("""async url => {
            const controller=new AbortController();
            const timer=setTimeout(()=>controller.abort(),8000);
            try{
                const r=await fetch(url,{method:"GET",credentials:"same-origin",redirect:"error",signal:controller.signal});
                if(!r.ok)return {status:r.status};
                const body=await r.text();
                return {status:r.status,body:body.length<=524288?body:""};
            }finally{clearTimeout(timer);}
        }""",url)
        if not isinstance(result,dict):
            diagnostics["detail_status"]="failed"
            return ""
        status=result.get("status")
        if type(status) is int and 100<=status<=599:
            diagnostics["detail_http"]=status
        diagnostics["detail_status"]="guarded" if status in (401,403,429) else "http_error"
        if status==401:
            return "logged_out:创作者数据中心登录失效"
        if status==403:
            return "verification_required:创作者数据中心权限检查"
        if status==429:
            return "rate_limited:创作者数据中心请求受限"
        if status!=200 or not isinstance(result.get("body"),str) or len(result["body"])>524288:
            return ""
        payload=json.loads(result["body"])
        note=creator_detail_note(url,payload,ident)
        if note is not None:
            diagnostics["detail_status"]=note["_mediahub_detail_status"]
            old=collected[ident]
            # Prefer existing full title/type metadata, use detail only for missing fields.
            detail={k:v for k,v in note.items() if k.startswith("_mediahub_")
                    or k in ("like_count","comment_count","collect_count","share_count") or not old.get(k)}
            collected[ident]=merge_creator_note(old,detail)
        else:
            data=payload.get("data") if isinstance(payload,dict) else None
            actual=note_id(data.get("note_info") or data.get("noteInfo")) if isinstance(data,dict) else ""
            diagnostics["detail_status"]="id_mismatch" if actual and actual!=ident else "unparsed"
        return ""
    except Exception:
        diagnostics["detail_status"]="unparsed" if diagnostics.get("detail_http")==200 else "failed"
        return ""


def merge_creator_note(previous, current):
    """A sparse duplicate response cannot erase an earlier explicit count."""
    if not isinstance(previous,dict):
        return current
    merged=dict(previous)
    merged.update(current)
    values=note_metrics(previous)
    values.update(note_metrics(current))
    merged["_mediahub_creator_counts"]={
        {"reads":"readCount","plays":"playCount","impressions":"impressionCount"}[k]:v
        for k,v in values.items()
    }
    return merged


# Read visible, explicitly labelled counts only inside a row/card linked to a
# known note ID. Do not scrape unlabeled icons, unrelated totals or page text.
_CREATOR_VISIBLE_JS = r"""ids => {
 const wanted=new Set(ids), out=new Map();
 const selector="a[href],[data-note-id]";
 const links=[...document.querySelectorAll(selector)];
 const noteId=a=>{
   const value=a.getAttribute("data-note-id");
   if(value)return /^[a-f0-9]{24}$/i.test(value)?value:"";
   if(!a.hasAttribute("href"))return "";
   try{const u=new URL(a.href,location.href);
     if(u.protocol!=="https:"||u.port||u.username||u.password)return "";
     if(!["creator.xiaohongshu.com","www.xiaohongshu.com","xiaohongshu.com"].includes(u.hostname))return "";
     const path=u.pathname.match(/(?:explore|discovery\/item|note)\/([a-f0-9]{24})(?:\/|$)/i);
     const id=(path&&path[1])||u.searchParams.get("noteId")||u.searchParams.get("note_id")||"";
     return /^[a-f0-9]{24}$/i.test(id)?id:"";
   }catch{return "";}
 };
 for(const link of links){
   const id=noteId(link);if(!wanted.has(id)||!link.getClientRects().length)continue;
   if(getComputedStyle(link).visibility!=="visible")continue;
   if(!out.has(id))out.set(id,{noteId:id});
   const tableRow=link.closest("tr");
   let node=tableRow||(link.hasAttribute("data-note-id")?link:link.parentElement);
   for(let depth=0;node&&depth<5;depth++,node=node.parentElement){
     if(["TABLE","TBODY","BODY","HTML"].includes(node.tagName))break;
     const text=node.innerText||"";
     if(!text.trim()||text.length>1500)break;
     const seen=new Set([node,...node.querySelectorAll(selector)].map(noteId).filter(Boolean));
     if(seen.size!==1||!seen.has(id))break;
     const values={};
     // A real table may put the label only in its column heading.
     const table=node.tagName==="TR"&&node.closest("table");
     const header=table&&table.tHead&&table.tHead.rows.length===1&&table.tHead.rows[0];
     const aligned=header&&header.cells.length===node.cells.length&&
       [...header.cells,...node.cells].every(c=>c.rowSpan===1&&c.colSpan===1&&c.getClientRects().length);
     for(const [key,label] of [["readCount","阅读量|阅读数|观看量|观看数"],["playCount","视频播放量|视频播放数|播放量|播放数"],["impressionCount","曝光量|曝光数"]]){
       const pattern=new RegExp("(?:^|\\s)(?:"+label+")\\s*[：:]?\\s*([0-9][0-9,.]*[万亿千wW]?\\+?)(?=$|\\s)","g");
       // In a table a title or another column can literally contain "播放量 999".
       // Only a unique aligned header establishes the meaning of a table cell.
       const found=table?[]:[...text.matchAll(pattern)].map(m=>m[1]);
       if(found.length===1)values[key]=found[0];
       if(!found.length&&aligned){
         const columns=[...header.cells].filter(c=>new RegExp("^(?:"+label+")$").test(c.innerText.trim()));
         if(columns.length===1){
           const count=node.cells[columns[0].cellIndex].innerText.trim();
           if(/^[0-9][0-9,.]*[万亿千wW]?\+?$/.test(count))values[key]=count;
         }
       }
     }
     if(Object.keys(values).length){out.set(id,{...out.get(id),...values});break;}
   }
 }
 return Array.from(out.values());
}"""


def is_creator_manager(page):
    from urllib.parse import urlsplit
    try:
        url=urlsplit(str(getattr(page,"url","")))
        return (url.scheme=="https" and url.netloc=="creator.xiaohongshu.com"
                and url.path.rstrip("/")=="/new/note-manager")
    except (ValueError,TypeError):
        return False


async def read_visible_creator_metrics(page,collected):
    if not is_creator_manager(page):
        return
    missing=[ident for ident,note in collected.items()
             if not {"reads","plays","impressions"}<=note_metrics(note).keys()][:200]
    if not missing:
        return
    try:
        rows=await page.evaluate(_CREATOR_VISIBLE_JS,missing)
    except Exception:
        return
    if not is_creator_manager(page) or not isinstance(rows,list):
        return
    seen=set()
    for row in rows:
        ident=note_id(row)
        if ident not in missing:
            continue
        # Native explicit values, including zero, take priority over UI.
        seen.add(ident)
        current=collected[ident]
        visible=note_metrics(row)
        native=note_metrics(current)
        if any(k not in native for k in visible):
            collected[ident]=merge_creator_note(row,current)
    return len(seen)


async def read_xhs_own_works(public_fetch,creator_fetch,browser,identity,*,creator_login,
                             block_media=False,observations=None,diagnostics=None,blocked=None):
    """Use the existing guarded operation and account-owned browser profile.

    With no saved creator authorization, only enrich IDs from a successful
    own-profile collection; never import unrelated creator-only notes.
    """
    diagnostics=diagnostics if diagnostics is not None else {}
    blocked=blocked or (lambda error: False)
    creator_result=None
    public=[]
    async def once(*args,**kwargs):
        nonlocal creator_result
        if creator_result is None:
            try:
                # Compatibility with an older, unmodified or third-party fetcher:
                # never retry a browser operation after an ambiguous failure.
                from inspect import signature
                if "own_note_ids" in signature(creator_fetch).parameters:
                    kwargs.update(traffic=diagnostics,own_note_ids=None if creator_login else tuple(
                        w["item_id"] for w in public if isinstance(w,dict) and w.get("item_id")))
                creator_result=await creator_fetch(*args,**kwargs)
            except Exception:
                creator_result=([],"creator_fetch_error")
        return creator_result
    async def enrich(items,allow_new):
        return await enrich_xhs_work_metrics(items,once,browser,identity,creator_login=True,
            block_media=block_media,observations=observations,allow_creator_only=allow_new,
            diagnostics=diagnostics)
    if creator_login:
        items=await enrich([],True)
        if items and (diagnostics.get("plays") or diagnostics.get("reads")):
            diagnostics["source"]="creator_first"
            return items,"",True
        if creator_result and blocked(creator_result[1]):
            return [],creator_result[1],False
    public,err=await public_fetch()
    if blocked(err):
        return public,err,False
    if creator_login or (public and not err):
        items=await enrich(public,creator_login)
        diagnostics["source"]="creator_first" if creator_login else "matched_live_profile"
        if items:
            return items,"",bool(diagnostics.get("reads") or diagnostics.get("plays"))
    else:
        diagnostics["reason"]="creator_not_authorized"
    return public,err,False


def save_ks_partial(account_id, when, works, destination=None):
    """Only write fields the creator actually returned, after source commit."""
    from datetime import timezone
    from .metrics import Store
    from .upstream import DEFAULT_STORE, FIELD_MAP
    if when.tzinfo is None:
        when=when.replace(tzinfo=timezone.utc)
    saved=0
    try:
        store=Store(destination or DEFAULT_STORE)
        batch=[]
        for work in works:
            fields={key:work[col] for col,key in FIELD_MAP.items()
                    if type(work.get(col)) is int and 0<=work[col]<2**63}
            if fields:
                batch.append(("kuaishou",str(account_id),work["item_id"],when,fields,"ks_creator_partial"))
            if len(batch)>=200:
                store.observe_batch(batch)
                saved+=len(batch)
                batch.clear()
        if batch:
            store.observe_batch(batch)
            saved+=len(batch)
    except Exception as exc:
        log.warning("KS partial metric observation save failed: %s",type(exc).__name__)
    return saved


def save_xhs_observations(account_id, observations, destination=None):
    """Store separately sourced metrics only after upstream work commit."""
    from .metrics import Store
    from .upstream import DEFAULT_STORE
    saved=0
    try:
        store = Store(destination or DEFAULT_STORE)
        pending = []
        for item_id, (when, values) in observations.items():
            pending.append(("xhs", str(account_id), item_id, when, values, "xhs_creator_note_manager"))
            if len(pending) >= 200:
                store.observe_batch(pending)
                saved+=len(pending)
                pending.clear()
        if pending:
            store.observe_batch(pending)
            saved+=len(pending)
    except Exception as exc:
        log.warning("XHS metric observation save failed: %s", type(exc).__name__)
        return {"saved_notes":saved,"save_status":"failed"}
    result={"saved_notes":saved,"save_status":"saved"}
    # One snapshot per distinct note, after all batches have committed.
    reads=[values["reads"] for _,values in observations.values() if "reads" in values]
    if reads:
        result.update(saved_reads=len(reads),saved_read_total=sum(reads))
    return result


async def enrich_xhs_work_metrics(items, fetcher, browser, identity, *,
                                 creator_login: bool, block_media: bool = False, observations=None,
                                 allow_creator_only=False, diagnostics=None):
    """Enrich own XHS works from Creator Center's note manager when authorized."""
    if diagnostics is None:
        diagnostics={}
    if (not items and not allow_creator_only) or not creator_login or browser is None or identity is None:
        diagnostics["reason"]="creator_not_authorized" if not creator_login else "not_attempted"
        return items
    try:
        notes, _error = await fetcher(
            browser, identity, settle_ms=2400, block_media=block_media
        )
    except Exception as exc:
        log.debug("小红书创作者中心阅读量补全暂不可用: %s", type(exc).__name__)
        diagnostics["reason"]="creator_fetch_error"
        return items
    if _error or not notes:
        diagnostics["reason"]="creator_not_authorized" if str(_error).startswith("logged_out") else "creator_fetch_error" if _error else "creator_no_notes"
        return items
    when = datetime.now(timezone.utc)
    by_id = {}
    for note in notes:
        if not isinstance(note, dict):
            continue
        ident = note_id(note)
        if ident:
            by_id[ident] = merge_creator_note(by_id.get(ident),note)
    if allow_creator_only:
        existing={str(work.get("item_id") or "") for work in items}
        items=list(items)
        for ident,note in by_id.items():
            if ident not in existing:
                work=creator_work(note)
                if work is not None:
                    items.append(work)
    diagnostics.update({"notes":len(by_id),"reads":0,"impressions":0})
    for state in ("empty_series","unmapped_series","explicit_counts"):
        count=sum(n.get("_mediahub_detail_status")==state for n in by_id.values())
        if count:
            diagnostics["detail_"+state]=count
    for work in items:
        note = by_id.get(str(work.get("item_id") or ""))
        if not note:
            continue
        values = note_metrics(note)
        # A verified detail response can contain engagement totals even
        # when traffic totals are absent. Do not discard those observations.
        if note.get("_mediahub_detail_status") in ("explicit_counts","empty_series","unmapped_series"):
            for field in ("like_count","comment_count","collect_count","share_count"):
                count=_xhs_metric_count(note.get(field))
                if count is not None:
                    work[field]=count
        if "plays" in values:
            work["play_count"] = values["plays"]
            diagnostics["plays"]=diagnostics.get("plays",0)+1
        elif "reads" in values:
            work["play_count"] = values["reads"]  # Native CreatorHub legacy display field.
        if "reads" in values:
            diagnostics["reads"]+=1
        if "impressions" in values:
            diagnostics["impressions"]+=1
        if values and observations is not None:
            observations[str(work["item_id"])] = (when, values)
    diagnostics["reason"]="play_observed" if diagnostics.get("plays") else "read_observed" if diagnostics["reads"] else "exposure_only" if diagnostics["impressions"] else "no_read_fields"
    log.info("XHS creator traffic: notes=%d reads=%d impressions=%d status=%s",diagnostics["notes"],diagnostics["reads"],diagnostics["impressions"],diagnostics["reason"])
    return items


def merge_creator_profile_counts(public, creator):
    """Fill only missing counts from the authenticated same user's creator profile."""
    if not isinstance(public,dict) or not isinstance(creator,dict):
        return public
    # A browser can contain several accounts. Do not blend mismatched identities.
    public_ids=profile_identities(public)
    if len(public_ids)!=1 or public_ids!=profile_identities(creator):
        return public
    # The native response may put identity and counts in separate, known
    # profile scopes. Normalize those scopes before filling missing counts.
    current=profile_counts(public)
    incoming=profile_counts(creator)
    result=dict(public)
    for field,target in (("follower_count","follower_count"),("aweme_count","note_count")):
        if field not in current and field in incoming:
            result[target]=incoming[field]
    return result


PROFILE_SCOPES=("basic_info","basicInfo","user","userInfo","user_info","personalInfo","personal_info","statistics","stats")
PROFILE_COUNTS={
    "follower_count":("fans","fans_count","fansCount","fansNum","followerCount","follower_count"),
    "aweme_count":("notes","note_count","noteCount","notesCount","publishNoteCount","aweme_count","ndiscovery"),
}

def profile_nodes(data):
    if not isinstance(data,dict):
        return []
    nodes=[data]
    for node in (data,):
        for key in PROFILE_SCOPES:
            if isinstance(node.get(key),dict):
                nodes.append(node[key])
    for node in list(nodes[1:]):
        for key in PROFILE_SCOPES:
            if isinstance(node.get(key),dict):
                nodes.append(node[key])
    return nodes

def profile_counts(data):
    """Explicit profile count fields only; never treat likes or follows as fans."""
    result={}
    for node in profile_nodes(data):
        for field,aliases in PROFILE_COUNTS.items():
            if field in result:
                continue
            for key in aliases:
                value=node.get(key)
                if isinstance(value,dict):
                    value=value.get("count",value.get("value"))
                count=_xhs_metric_count(value)
                if count is not None and count>0:
                    result[field]=count
                    break
        for item in node.get("interactions",[]) if isinstance(node.get("interactions"),list) else []:
            if not isinstance(item,dict):
                continue
            kind=str(item.get("type") or item.get("name") or "").lower()
            field={"fans":"follower_count","follower":"follower_count","notes":"aweme_count","note":"aweme_count"}.get(kind)
            count=_xhs_metric_count(item.get("count"))
            if field and field not in result and count is not None and count>0:
                result[field]=count
    return result

def flatten_creator_profile(data):
    result=dict(data)
    for node in profile_nodes(data):
        for key in ("user_id","userId","red_id","redId","nickname","nick_name","nickName","name","userName","avatar","head_img","userImage"):
            value=node.get(key)
            if isinstance(value,str) and value and not result.get(key):
                result[key]=value
    result.update(profile_counts(data))
    if "aweme_count" in result:
        result["note_count"]=result["aweme_count"]
    return result

def profile_identities(data):
    return {str(n[k]) for n in profile_nodes(data) for k in ("user_id","userId")
            if isinstance(n.get(k),str) and n[k]}


def own_profile_metrics(author, expected_uid):
    if not expected_uid or not isinstance(author,dict):
        return {}
    if profile_identities(author)!={str(expected_uid)}:
        return {}
    return profile_counts(author)

_PAGERS=".el-pagination,.ant-pagination,.d-pagination,.reds-pagination,.pagination,[role=navigation][aria-label=分页]"
_NEXT_BUTTONS=('.el-pagination button.btn-next, .ant-pagination-next button, '
               '.d-pagination button.d-pagination-next, .reds-pagination button.next, '
               'button[title="下一页"], [role="button"][aria-label="下一页"], button[aria-label="Next page"]')

async def _native_page_control(page):
    """Only a single next button or an explicit successor in one visible pager."""
    controls=page.locator(_NEXT_BUTTONS).filter(visible=True)
    if await controls.count():
        return controls.first if await controls.count()==1 else False
    pagers=page.locator(_PAGERS).filter(visible=True)
    if not await pagers.count():
        return None
    if await pagers.count()!=1:
        return False
    active=pagers.first.locator('[aria-current=page],.is-active,.active,.ant-pagination-item-active,.d-pagination-item-active')
    if await active.count()!=1:
        return False
    number=(await active.first.inner_text(timeout=600)).strip()
    if not re.fullmatch("[0-9]{1,4}",number):
        return False
    next_item=pagers.first.locator('button,[role=button],li:not(:has(button,[role=button],a))').filter(
        has_text=re.compile(r"^\s*"+str(int(number)+1)+r"\s*$"),visible=True)
    if await next_item.count()!=1 or await next_item.first.evaluate(
            "el=>!!el.closest('a,form,[disabled],[aria-disabled=true],.disabled,.is-disabled')"):
        return False
    return next_item.first


_SCROLL_MANAGER_LIST=r"""ids=>{
    if(location.origin!=='https://creator.xiaohongshu.com'||location.pathname.replace(/\/$/,'')!=='/new/note-manager')return false;
    const known=new Set(ids), containers=new Set();
    for(const el of document.querySelectorAll('[data-note-id],a[href*="/explore/"]')){
        if(!el.getClientRects().length)continue;
        const id=el.dataset.noteId||el.pathname?.split('/')[2];
        if(!known.has(id))continue;
        for(let n=el.parentElement;n;n=n.parentElement){
            if(n.scrollHeight<=n.clientHeight+1||n.clientHeight<100)continue;
            if(n===document.scrollingElement||/^(auto|scroll)$/.test(getComputedStyle(n).overflowY)){
                containers.add(n);break;
            }
        }
    }
    // Some virtual lists have cards with JS handlers and no note links.
    // Scroll only a single visible note-list viewport on the verified manager.
    if(!containers.size){
        for(const el of document.querySelectorAll('.note-item,.note-card,[class*="note-item"],[class*="note-card"],[class*="note-list"]')){
            if(!el.getClientRects().length)continue;
            for(let n=el;n;n=n.parentElement){
                if(n.clientHeight<100||n.scrollHeight<=n.clientHeight+1)continue;
                if(n===document.scrollingElement||/^(auto|scroll)$/.test(getComputedStyle(n).overflowY)){
                    containers.add(n);break;
                }
            }
        }
    }
    if(containers.size!==1)return false;
    const [list]=containers;
    if(list.scrollTop+list.clientHeight>=list.scrollHeight-1)return false;
    list.scrollTop=list.scrollHeight;
    return true;
}"""

async def collect_creator_pages(page, responses, handler, collected, *, max_pages=25, visible_reader=None, may_continue=None):
    """Follow the native manager, stopping at the first page without new IDs."""
    for _ in range(max_pages-1):
        if may_continue is not None and not await may_continue():
            break
        before=len(collected)
        try:
            button=page.get_by_role("button",name="下一页",exact=True).first
            if not await button.is_visible():
                # Icon-only pagination on the creator manager. Never click a
                # generic arrow or a link directing the account to another page.
                if not is_creator_manager(page):
                    break
                button=await _native_page_control(page)
                if button is None:
                    # Network responses often precede the first pager render.
                    await page.wait_for_timeout(450)
                    if not is_creator_manager(page):
                        break
                    button=await _native_page_control(page)
                if button is False or not is_creator_manager(page):
                    break
                if may_continue is not None and not await may_continue():
                    break
            if button is None:
                if await page.evaluate(_SCROLL_MANAGER_LIST,list(collected)[-200:]) is not True:
                    break
            else:
                if not await button.is_enabled() or await button.get_attribute("aria-disabled")=="true":
                    break
                await button.click(timeout=3000)
            await responses.wait(5000,handler,ready=lambda:len(collected)>before)
            if visible_reader is not None:
                await visible_reader(page,collected)
        except Exception:
            break
        if len(collected)<=before:
            break


def creator_list_version(url):
    """Match the manager routes in the pinned CreatorHub creator client."""
    from urllib.parse import urlsplit
    try:
        parts=urlsplit(url)
    except (ValueError,TypeError,AttributeError):
        return ""
    if parts.scheme!="https" or parts.netloc!="creator.xiaohongshu.com":
        return ""
    path=parts.path.lower().rstrip("/")
    if path=="/api/galaxy/v2/creator/note/user/posted":
        return "v2"
    if path.startswith("/api/galaxy/creator/note/") and path.rsplit("/",1)[-1] in {"posted","list","notes","page","records"}:
        return "legacy"
    return ""


def is_creator_note_response(url):
    return bool(creator_list_version(url))


def normalize_ks_feed(feed):
    """Normalize a known Kuaishou profile-feed item, not arbitrary metadata."""
    if not isinstance(feed,dict):
        return {}
    nested=feed.get("photo")
    photo=nested if isinstance(nested,dict) else feed
    ident=next((photo[k] for k in ("id","photoId","photo_id") if isinstance(photo.get(k),(str,int)) and not isinstance(photo.get(k),bool) and str(photo[k]).strip()),None)
    if ident is None:
        return {}
    if not isinstance(nested,dict):
        # Flat entries must include at least one actual work field to exclude user cards.
        if not any(k in photo for k in ("caption","timestamp","createTime","create_time","coverUrl","cover_url","viewCount","playCount","likeCount","realLikeCount","imgUrls")):
            return {}
    photo=dict(photo)
    photo["id"]=str(ident).strip()
    if "timestamp" not in photo:
        photo["timestamp"]=photo.get("createTime",photo.get("create_time",0))
    return {**feed,"photo":photo}
