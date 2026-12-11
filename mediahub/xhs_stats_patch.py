"""Version-checked XHS profile and creator-center traffic repairs for CreatorHub."""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
import re
from pathlib import Path

from .source_patch import blob_sha, replace_source, source_file

log = logging.getLogger("mediahub.xhs_stats_patch")

PATCHES = {
    "app/browser/xhs_fetcher.py": (
        "a1f594e99c0c150a7c498b5ddf4e7cd05e469906",
        (
            ('''                            "fans_count", "fansCount", "note_count", "noteCount"):''',
             '''                            "fans_count", "fansCount", "fansNum", "fans",
                            "followerCount", "follower_count", "note_count",
                            "noteCount", "notesCount", "notes", "publishNoteCount"):'''),
            ('''        "images": str(creator_data.get("avatar") or creator_data.get("head_img") or ""),
        "ok": 1,''',
             '''        "images": str(creator_data.get("avatar") or creator_data.get("head_img") or ""),
        "follower_count": (creator_data.get("fansCount") or creator_data.get("fans_count")
                           or creator_data.get("fansNum") or creator_data.get("fans")
                           or creator_data.get("followerCount") or creator_data.get("follower_count") or ""),
        "note_count": (creator_data.get("noteCount") or creator_data.get("note_count")
                       or creator_data.get("notesCount") or creator_data.get("notes")
                       or creator_data.get("publishNoteCount") or ""),
        "ok": 1,'''),
        ),
    ),
    "app/platforms/xhs/extract.py": (
        "cc246de24bdd437e4b8a29716d250c9d49c5f537",
        (
            ('''    fans = _num(_first(u, "fans", "follower_count", default=0)) or \\
        _interaction(u, "fans", "follower")
    notes = _num(_first(u, "notes", "note_count", "ndiscovery", default=0)) or \\
        _interaction(u, "notes", "note")''',
             '''    fans = _num(_first(u, "fans", "follower_count", "fans_count", "fansCount",
                         "fansNum", "followerCount", default=0)) or \\
        _interaction(u, "fans", "follower")
    notes = _num(_first(u, "notes", "note_count", "noteCount", "notesCount",
                          "publishNoteCount", "aweme_count", "ndiscovery", default=0)) or \\
        _interaction(u, "notes", "note")'''),
        ),
    ),
    "app/platforms/xhs/creator_api.py": (
        "bf38e35fdb6aef0df5b6e830cb007f9825f1d45a",
        (
            ('''        "follower_count": _cnum(f("fansCount", "fans", "fansNum", "followerCount")),
        "aweme_count": _cnum(f("noteCount", "notesCount", "notes", "publishNoteCount")),''',
             '''        "follower_count": _cnum(f("fansCount", "fans_count", "fans", "fansNum", "followerCount", "follower_count")),
        "aweme_count": _cnum(f("noteCount", "note_count", "notesCount", "notes", "publishNoteCount", "aweme_count")),'''),
        ),
    ),
    "app/services/account_profiles.py": (
        "67cd8a5660e40c9168827c8d2d54bd5a61969ce2",
        (
            ('''        if prof and (prof.get("nickname") or prof.get("douyin_id")):
            with get_session() as s:
                acc = s.get(DouyinAccount, account_id)
                if acc:
                    now_utc = datetime.utcnow()
                    if prof.get("nickname"):
                        acc.nickname = prof["nickname"]
                    acc.sec_uid = prof.get("sec_uid") or acc.sec_uid
                    acc.douyin_id = prof.get("douyin_id") or acc.douyin_id
                    acc.avatar = prof.get("avatar") or acc.avatar
                    acc.follower_count = prof.get("follower_count") or acc.follower_count
                    acc.aweme_count = prof.get("aweme_count") or acc.aweme_count
                    acc.status = "active"
                    acc.last_active_at = now_utc
                    acc.last_keepalive_at = now_utc
                    acc.keepalive_note = "小红书创作者登录态有效"
                    s.add(acc); s.commit()
            return _done("ok")''',
             '''        if prof and (prof.get("nickname") or prof.get("douyin_id")
                     or prof.get("follower_count") or prof.get("aweme_count")):
            with get_session() as s:
                acc = s.get(DouyinAccount, account_id)
                if acc:
                    now_utc = datetime.utcnow()
                    if prof.get("nickname"):
                        acc.nickname = prof["nickname"]
                    acc.sec_uid = prof.get("sec_uid") or acc.sec_uid
                    acc.douyin_id = prof.get("douyin_id") or acc.douyin_id
                    acc.avatar = prof.get("avatar") or acc.avatar
                    acc.follower_count = prof.get("follower_count") or acc.follower_count
                    acc.aweme_count = prof.get("aweme_count") or acc.aweme_count
                    acc.status = "active"
                    acc.last_active_at = now_utc
                    acc.last_keepalive_at = now_utc
                    acc.keepalive_note = "小红书创作者登录态有效"
                    s.add(acc)
                    if getattr(app_runtime.cfg.engine, "work_health_stat_snapshots", True):
                        day = (now_utc + timedelta(hours=8)).strftime("%Y-%m-%d")
                        snap = s.exec(select(AccountStatSnapshot).where(
                            AccountStatSnapshot.account_id == account_id,
                            AccountStatSnapshot.date == day,
                        )).first()
                        if not snap:
                            snap = AccountStatSnapshot(platform="xhs", account_id=account_id, date=day)
                        snap.follower_count = int(acc.follower_count or 0) or snap.follower_count
                        snap.aweme_count = int(acc.aweme_count or 0) or snap.aweme_count
                        s.add(snap)
                    s.commit()
            return _done("ok")'''),
        ),
    ),
    "app/engine/health_probes.py": (
        "111dd88600066b0ad31cfe3c7ee36d02a642542a",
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
        "3e021ced87293c4727c614d686c474f303055e9e",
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


def all_edits(relative):
    return PATCHES[relative][1] + UPGRADE_EDITS.get(relative, ())



def transform(relative: str, raw: bytes):
    entry = PATCHES.get(relative)
    if entry is None:
        return None, "unknown_file"
    expected, _ = entry
    edits = all_edits(relative)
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


READ_KEYS = ("readCount","read_count","viewCount","view_count","views","playCount","play_count")
IMPRESSION_KEYS = ("impression","impressions","impressionCount","impression_count",
                   "exposureCount","exposure_count")


def note_metrics(note):
    result = {}
    for metric, keys in (("reads", READ_KEYS), ("impressions", IMPRESSION_KEYS)):
        for scope in (note, note.get("stat")):
            if not isinstance(scope, dict):
                continue
            for key in keys:
                count = _xhs_metric_count(scope.get(key))
                if count is not None:
                    result[metric] = count
                    break
            if metric in result:
                break
    return result


def save_xhs_observations(account_id, observations, destination=None):
    """Store separately sourced metrics only after upstream work commit."""
    from .metrics import Store
    from .upstream import DEFAULT_STORE
    try:
        store = Store(destination or DEFAULT_STORE)
        pending = []
        for item_id, (when, values) in observations.items():
            pending.append(("xhs", str(account_id), item_id, when, values, "xhs_creator_note_manager"))
            if len(pending) >= 200:
                store.observe_batch(pending)
                pending.clear()
        if pending:
            store.observe_batch(pending)
    except (OSError, ValueError, OverflowError) as exc:
        log.warning("XHS metric observation save failed: %s", type(exc).__name__)
    except Exception as exc:
        log.warning("XHS metric observation save failed: %s", type(exc).__name__)


async def enrich_xhs_work_metrics(items, fetcher, browser, identity, *,
                                 creator_login: bool, block_media: bool = False, observations=None):
    """Enrich own XHS works from Creator Center's note manager when authorized."""
    if not items or not creator_login or browser is None or identity is None:
        return items
    try:
        notes, _error = await fetcher(
            browser, identity, settle_ms=2400, block_media=block_media
        )
    except Exception as exc:
        log.debug("小红书创作者中心阅读量补全暂不可用: %s", type(exc).__name__)
        return items
    if _error or not notes:
        return items
    when = datetime.now(timezone.utc)
    by_id = {}
    for note in notes:
        if not isinstance(note, dict):
            continue
        note_id = str(note.get("noteId") or note.get("note_id") or note.get("id") or "").strip()
        if note_id:
            by_id[note_id] = note
    for work in items:
        note = by_id.get(str(work.get("item_id") or ""))
        if not note:
            continue
        values = note_metrics(note)
        if "reads" in values:
            work["play_count"] = values["reads"]  # Native CreatorHub legacy display field.
        if values and observations is not None:
            observations[str(work["item_id"])] = (when, values)
    return items
