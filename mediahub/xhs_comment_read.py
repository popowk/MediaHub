"""Bounded XHS own-work comment read using the existing account guard and transport."""
from __future__ import annotations


async def read_own_comments(service, account_id, identity, state, proxy, item_id,
                            xsec_token, known, *, fetch_browser, flatten, parse,
                            classify, hard_categories):
    # Native resolver preserves publish-account and managed-browser isolation.
    mode=service._xhs_effective_read_mode(identity)
    source="browser" if mode=="browser" else "api"
    cfg=service.cfg.engine
    max_scrolls=max(1,min(18,int(cfg.comment_max_scrolls or 6)))
    partial=False
    token=str(xsec_token or "").strip()

    def normalized(raw):
        out={}
        for row in flatten(raw):
            parsed=parse(row)
            if parsed and parsed.get("comment_id") and parsed["comment_id"] not in known:
                out[parsed["comment_id"]]=parsed
        return list(out.values())

    if mode in ("api","hybrid"):
        if mode=="hybrid" and service._xhs_family_api_in_cooldown("xhs",identity):
            # Do not use the alternate transport to evade an existing API hold.
            return [],"risk_deferred:小红书评论 API 冷却中","api",mode,False
        client=service._xhs_client(identity,state,proxy)
        if client is None:
            if mode=="api":
                return [],"小红书账号缺 a1 Cookie,无法抓评论",source,mode,False
        else:
            try:
                # Native collector handles root comments, replies, shared
                # request limits, and its own managed HTTP session.
                page=await client.collect_note_comments(
                    item_id,xsec_token=token,xsec_source="pc_feed",
                    max_comments=max(40,min(400,max_scrolls*25)),
                    max_requests=max(2,min(18,max_scrolls+2)),
                    include_replies=True,stop_cids=known,
                    request_interval=max(1.2,float(getattr(cfg,"xhs_item_gap_seconds",2.0) or 2.0)*0.72))
                raw=page.get("comments") if isinstance(page,dict) else None
                if not isinstance(raw,list) or any(not isinstance(row,dict) for row in raw):
                    # Malformed or ambiguous data is not a valid zero result.
                    return [],"risk_ambiguous_response:小红书评论响应结构异常",source,mode,False
                partial=page.get("has_more") is not False
                fresh=normalized(raw)
                # Respect genuine empty results and incremental known rows.
                # Only an unconfirmed empty frontier can try a browser once.
                if raw or (not partial and token) or mode=="api":
                    if not raw and partial:
                        return [],"小红书评论读取不完整",source,mode,True
                    return fresh,"",source,mode,partial
            except Exception as exc:
                category,_=classify(exc)
                if category in hard_categories or mode=="api":
                    return [],exc,source,mode,False
                # An ordinary read failure can fall back once in hybrid mode.
            finally:
                service._sync_xhs_family_client_cookies("xhs",account_id,client,state)
        source="browser_fallback"
    if identity is None or not callable(getattr(service.browser,"visible_page",None)):
        return [],"小红书浏览器读取通道未就绪",source,mode,False
    raw,error=await fetch_browser(service.browser,identity,item_id,known,
        xsec_token=token,xsec_source="pc_feed",max_scrolls=max_scrolls,
        block_media=cfg.block_media_resources,include_replies=True)
    return normalized(raw or []),error or "",source,mode,bool(error and raw)
