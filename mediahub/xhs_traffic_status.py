"""Fixed, redacted explanations shared by sync runs and issue summaries."""
LIST_STATUS = {
    "absent": "创作者管理页未收到已识别的作品列表响应",
    "empty": "创作者中心返回空作品列表",
    "unparsed": "创作者作品列表结构未识别",
    "id_mismatch": "创作者列表与本人公开作品 ID 未匹配",
    "guarded": "创作者中心需要登录或验证，或请求受限",
    "navigation_failed": "创作者管理页打开失败",
    "wrong_page": "未停留在创作者笔记管理页",
    "http_error": "创作者作品列表 HTTP 异常",
    "matched": "已识别创作者作品列表",
}
DETAIL_STATUS = {
    "http_error": "数据中心详情 HTTP 异常",
    "guarded": "数据中心详情访问受限",
    "failed": "数据中心详情读取失败",
    "unparsed": "数据中心详情结构未识别",
    "id_mismatch": "数据中心详情与请求的作品 ID 不符",
    "empty_series": "数据中心未提供累计指标，统计序列为空",
    "unmapped_series": "数据中心统计序列口径未确认",
    "explicit_counts": "数据中心返回明确累计指标",
}


def traffic_issue(event):
    """Recoveries with explicit play coverage are not failed collections."""
    reason = event.get("traffic_reason")
    if event.get("traffic_save_status") == "failed":
        return "创作者流量快照写入失败"
    if not isinstance(reason, str) or reason in ("play_observed", "not_attempted"):
        return None
    detail = event.get("traffic_detail_status")
    listing = event.get("traffic_list_status")
    if detail=="http_error" and event.get("traffic_detail_http")==406:
        return "数据中心拒绝详情请求（HTTP 406），未确认指标"
    if isinstance(detail, str) and detail in DETAIL_STATUS and detail != "explicit_counts":
        return DETAIL_STATUS[detail]
    if listing=="absent" and reason=="creator_no_notes" and type(event.get("traffic_visible_ids")) is int:
        return ("未收到创作者列表，页面未匹配本人作品" if event["traffic_visible_ids"]==0 else
                "未收到创作者列表，已匹配的作品没有可确认流量指标")
    if isinstance(listing, str) and listing in LIST_STATUS and listing != "matched":
        return LIST_STATUS[listing]
    return {
        "creator_no_notes": "创作者中心未返回作品数据",
        "creator_fetch_error": "创作者中心读取失败",
        "creator_not_authorized": "未确认创作者中心读取授权",
        "no_read_fields": "创作者作品无可识别的流量字段",
        "exposure_only": "创作者作品仅返回曝光量",
    }.get(reason)
