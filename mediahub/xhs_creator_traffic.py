"""Read-only traffic recovery inside the guarded, account-owned creator page."""
from __future__ import annotations

import re

from .xhs_stats_patch import (
    collect_creator_pages, creator_list_version, creator_note_rows, is_creator_detail_response,
    is_creator_manager, is_creator_note_response, merge_creator_details,
    merge_creator_note, note_metrics, probe_creator_note_detail,
    read_visible_creator_metrics, remember_creator_detail,
)

_MANAGER = "https://creator.xiaohongshu.com/new/note-manager"
_BLOCKED = {401: "logged_out", 403: "verification_required", 429: "rate_limited",
            461: "verification_required", 471: "verification_required"}


def manager_note_id(row):
    """Match a note, never a tag, statistic, media ID or conflicting wrapper."""
    if not isinstance(row, dict):
        return ""
    candidates = set()
    for node in (row, *(row.get(k) for k in ("note","noteInfo","note_info","noteCard","note_card"))):
        if not isinstance(node, dict):
            continue
        for key in ("noteId","note_id","id"):
            value = node.get(key)
            if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{24}", value.strip()):
                candidates.add(value.strip())
    return next(iter(candidates)) if len(candidates)==1 else ""


async def read_manager_traffic(page, account_id, own_note_ids, traffic, page_failure, inbox):
    """Do not treat a missing native list as a confirmed empty account.

    A saved creator login can supply its own list. For a live profile without a
    saved creator login, use public work IDs only to match native creator
    results or already-visible rows, never as evidence of a creator list.
    """
    restricted = own_note_ids is not None
    own = dict.fromkeys(i for i in (own_note_ids or ())
                        if isinstance(i, str) and re.fullmatch(r"[0-9a-fA-F]{24}", i))
    if restricted and not own:
        traffic["list_status"] = "id_mismatch"
        return [], ""
    rows, details, listed_ids = {}, {}, set()
    traffic["list_status"] = "absent"
    failure = ""

    def capture(response):
        nonlocal failure
        version = creator_list_version(response.url)
        listing = bool(version)
        if listing:
            traffic["list_version"] = version
        if not listing and not is_creator_detail_response(response.url):
            return False
        status = response.status
        if status in _BLOCKED:
            # Stop synchronously, including while a pagination response is pending.
            failure = _BLOCKED[status] + ":创作者中心访问受限"
            traffic["list_status" if listing else "detail_status"] = "guarded"
        if type(status) is int and 100 <= status <= 599:
            traffic["list_http" if listing else "detail_http"] = status
        return True

    async def consume(response):
        listing = is_creator_note_response(response.url)
        field = "list_status" if listing else "detail_status"
        if response.status != 200:
            traffic[field] = "guarded" if failure else "http_error"
            return
        try:
            body = await response.json()
        except Exception:
            traffic[field] = "unparsed"
            return
        if not listing:
            remember_creator_detail(details, response.url, body)
            if not details:
                traffic[field] = "unparsed"
            elif restricted and details.keys().isdisjoint(own):
                traffic[field] = "id_mismatch"
            elif traffic.get(field) in ("unparsed", "id_mismatch"):
                traffic.pop(field)
            return
        if (not isinstance(body, dict) or body.get("success") is False
                or body.get("code", 0) not in (0, "0")):
            traffic[field] = "unparsed"
            return
        found_container = nonempty = has_id = False
        for batch in creator_note_rows(body.get("data"), include_empty=True):
            found_container = True
            nonempty |= bool(batch)
            for row in batch:
                ident = manager_note_id(row)
                if not ident:
                    continue
                has_id = True
                if not restricted or ident in own:
                    listed_ids.add(ident)
                    # Canonical ID must survive a wrapper with its own row ID.
                    rows[ident] = merge_creator_note(rows.get(ident), {**row, "noteId": ident})
        traffic[field] = ("matched" if rows else "id_mismatch" if has_id else
                          "empty" if found_container and not nonempty else "unparsed")

    async def allowed():
        nonlocal failure
        if not failure:
            # The response callback may have set a guard during this await.
            signal = await page_failure(page)
            if signal and not failure:
                failure = str(signal).split(":", 1)[0] + ":创作者中心页面不可用"
        if failure:
            if traffic["list_status"] == "absent":
                traffic["list_status"] = "guarded"
            return False
        if not is_creator_manager(page):
            traffic["list_status"] = "wrong_page"
            return False
        return True

    # Exactly one listener, installed before navigation. Never visit the
    # unrelated publish form as a fallback, and never log a URL or payload.
    responses = inbox(page, capture)
    try:
        await page.goto(_MANAGER, wait_until="domcontentloaded", timeout=40000)
    except Exception:
        traffic["list_status"] = "navigation_failed"
        return [], "creator_fetch_error"
    if not await allowed():
        return [], failure
    await responses.wait(10000, consume, ready=lambda: bool(rows or failure))
    if not await allowed():
        return [], failure
    if rows:
        await read_visible_creator_metrics(page, rows)
        await collect_creator_pages(page, responses, consume, rows,
                                    visible_reader=read_visible_creator_metrics,
                                    may_continue=allowed,
                                    max_pages=25 if not restricted or len(rows)<len(own) else 1)
    if not await allowed():
        return [], failure
    if not rows and own:
        # Match only explicitly labelled values and exact IDs. Empty candidate
        # shells never become works, observations, or zero counts.
        candidates = {i: {"noteId": i} for i in own}
        matched_dom = await read_visible_creator_metrics(page, candidates)
        if matched_dom is not None:
            traffic["visible_ids"] = matched_dom
        rows.update((i, row) for i, row in candidates.items() if note_metrics(row))
        traffic["visible_notes"] = len(rows)
    # A native detail can arrive while reading the rendered manager, even
    # when the native list never arrives. Drain the existing listener once;
    # do not generate network traffic to manufacture a detail response.
    await responses.wait(150, consume, ready=lambda: bool(failure))
    if not await allowed():
        return [], failure
    traffic["matched_notes"] = len(listed_ids)
    if restricted:
        for i in details.keys() & own.keys():
            rows.setdefault(i, {"noteId": i})
    merge_creator_details(rows, details)
    if not await allowed():
        return [], failure

    # Same one-note request budget and persistent per-account rotation as
    # before. Never probe an unknown account after an explicit refusal, an
    # empty list, an unfamiliar schema, a redirect, or an identity mismatch.
    # Public work IDs only establish identity. They do not establish that the
    # creator detail API is available. On the real absent-list/406 path, use
    # only native responses and labelled visible rows; make no direct request.
    if traffic["list_status"] == "matched" and not traffic.get("detail_status"):
        pending = {i: row for i, row in rows.items() if not {"reads", "plays"}.intersection(note_metrics(row))}
        if pending:
            detail_error = await probe_creator_note_detail(page, pending, account_id=account_id,
                                                            diagnostics=traffic)
            if detail_error or not await allowed():
                return [], detail_error or failure
            for i, row in pending.items():
                if row.get("_mediahub_detail_status"):
                    rows[i] = row
    return list(rows.values()), ""
