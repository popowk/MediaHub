"""Common deterministic report sections, using only archived anonymized evidence."""
from __future__ import annotations

LABELS={"plays":"播放","impressions":"曝光","reads":"阅读","likes":"点赞",
        "comments":"评论","shares":"分享","favorites":"收藏"}
PLATFORMS={"douyin":"抖音","shipinhao":"视频号","xhs":"小红书","kuaishou":"快手","tiktok":"TikTok"}

def value(v):
    return "未知" if v is None else str(v)

def coverage(m):
    return f"{m['covered']}/{m['total']}"

def metric_rows(metrics):
    return [[LABELS.get(k,k),value(m["delta"]),coverage(m)] for k,m in metrics.items()]

def sections(evidence):
    yield ("核心指标",("指标","区间增量","有效作品 / 总作品"),metric_rows(evidence["totals"]))
    for key,title,field in (("platforms","平台表现","platform"),("account_groups","分组表现","label"),("accounts","账号表现","label")):
        rows=[]
        for item in evidence.get(key,[]):
            name=PLATFORMS.get(item.get("platform"),item.get("platform","")) if field=="platform" else item[field]
            if field=="label" and item.get("platform"):
                name+=" / "+PLATFORMS.get(item["platform"],item["platform"])
            for metric,delta,covered in metric_rows(item["metrics"]):
                rows.append([name,metric,delta,covered])
        if rows:
            yield (title,("范围","指标","区间增量","有效作品 / 总作品"),rows)
    comp=evidence.get("comparison")
    if comp:
        rows=[]
        for k,m in comp["totals"].items():
            rows.append([LABELS.get(k,k),value(m["current"]),value(m["previous"]),value(m["difference"]),
                         "未知" if m["percent"] is None else f"{m['percent']}%",
                         f"{m['matched']}/{m['common_works']}"])
        yield ("周期对比",("指标","匹配本期","匹配基期","差额","变化率","匹配 / 共同作品"),rows)

def notes(evidence):
    yield evidence["method"]
    yield "账号与分组为匿名编号；缺失不等于零，累计回落不代表负流量。"
    included=evidence.get("account_rows_included")
    total=evidence.get("account_count")
    if included is not None and total is not None and included<total:
        yield f"账号明细仅包含 {included}/{total} 个账号；总体统计仍包含本次查询范围。"
    if evidence.get("comparison"):
        comp=evidence["comparison"]
        yield f"基期（UTC）：{comp['start']} — {comp['end']}。{comp['method']}"
        yield "匹配作品的变化率不代表全部账号或平台增长率。"

def md_cell(value):
    return str(value).replace("\\","\\\\").replace("|",r"\|").replace("\n"," ").replace("\r"," ")

def markdown_sections(evidence):
    lines=["## 统计依据",""]
    lines.extend("- "+n for n in notes(evidence))
    for title,headers,rows in sections(evidence):
        lines.extend(["","## "+title,"","| "+" | ".join(map(md_cell,headers))+" |",
                      "| "+" | ".join("---" for _ in headers)+" |"])
        lines.extend("| "+" | ".join(map(md_cell,row))+" |" for row in rows)
    return "\n".join(lines)
