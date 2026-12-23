"""Explicit, aggregate-only AI report generation using an OpenAI-compatible API."""
from __future__ import annotations

from dataclasses import dataclass
from http.client import IncompleteRead
import json
import os
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    model: str
    api_key: str = ""
    reasoning_effort: str = ""
    report_style: str = "standard"
    custom_prompt: str = ""

    @classmethod
    def from_env(cls):
        return cls(os.getenv("MEDIAHUB_AI_BASE_URL", "").strip(),
                   os.getenv("MEDIAHUB_AI_MODEL", "").strip(),
                   os.getenv("MEDIAHUB_AI_API_KEY", ""))

    @property
    def enabled(self):
        return bool(self.base_url and self.model)

    def endpoint(self):
        parsed = urlsplit(self.base_url)
        if (not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("invalid AI base URL")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        ):
            raise ValueError("AI endpoint must use HTTPS or local HTTP")
        return self.base_url.rstrip("/") + "/chat/completions"


def follower_evidence(report):
    """Whitelist account-level totals; never expose account names or IDs."""
    source=report.get("followers")
    if not source:
        return None
    data={k:source[k] for k in ("start_date","end_date","total_accounts","end",
                                "end_covered","delta","covered","method")}
    data["trend"]=[{k:r[k] for k in ("date","value","covered")} for r in source["trend"][-30:]]
    groups={}
    for row in source["accounts"]:
        groups.setdefault(row["platform"],[]).append(row)
    data["platforms"]=[]
    for platform,rows in sorted(groups.items()):
        ends=[r["end"] for r in rows if r["end"] is not None]
        changes=[r["delta"] for r in rows if r["delta"] is not None]
        data["platforms"].append({"platform":platform,"total_accounts":len(rows),
                                  "end":sum(ends) if ends else None,"end_covered":len(ends),
                                  "delta":sum(changes) if changes else None,"covered":len(changes)})
    return data


def evidence(report):
    # No account IDs, work IDs, titles, private messages, or credentials.
    # Limit account rows and identify them only by anonymous sequence numbers.
    accounts=report["accounts"][:100]
    labels={(r["platform"],r["account_id"]):f"账号{i}" for i,r in enumerate(accounts,1)}
    groups=report.get("account_groups",[])[:50]
    group_labels={r["group"]:f"分组{i}" for i,r in enumerate(groups,1)}
    comparison=report.get("comparison")
    if comparison:
        comparison={k:v for k,v in comparison.items() if k not in ("accounts","account_groups")}
        comparison["accounts"]=[{"label":labels[(r["platform"],r["account_id"])],"platform":r["platform"],"metrics":r["metrics"]} for r in report["comparison"].get("accounts",[]) if (r["platform"],r["account_id"]) in labels]
        comparison["account_groups"]=[{"label":group_labels[r["group"]],"metrics":r["metrics"]} for r in report["comparison"].get("account_groups",[]) if r["group"] in group_labels]
    followers=follower_evidence(report)
    return {
        **({"followers":followers} if followers is not None else {}),
        "start": report["start"], "end": report["end"],
        "method": report["method"], "work_count": report["work_count"],
        "account_count": report["account_count"], "totals": report["totals"],
        "account_rows_included": min(len(report["accounts"]), 100),
        "platforms": report.get("platforms", []),
        **({"comparison":comparison} if comparison else {}),
        **({"weekly":report["weekly"]} if report.get("weekly") else {}),
        "account_groups":[{"label":group_labels[r["group"]],"account_count":r["account_count"],"work_count":r["work_count"],"metrics":r["metrics"]} for r in groups],
        "accounts": [
            {"label": f"账号{i}", "platform": row["platform"],
             "group_label":group_labels.get(row.get("group")),
             "work_count": row["work_count"], "metrics": row["metrics"]}
            for i, row in enumerate(accounts, 1)
        ],
    }


SYSTEM = """你是新媒体运营分析助手。依据给定的结构化观测数据输出中文运营报告，
包括总体表现、平台及匿名账号和分组表现、数据覆盖与限制、下一阶段可执行建议。分组按当前配置归类历史观测，不代表历史分组归属。
所有数值必须来自证据；不得把缺失、来源变化或无新观测视为零，不得将播放、
曝光、阅读混为一谈，不得凭空推断内容选题、因果关系、环比或用户人数。仅在 comparison 存在时分析周期对比，明确同作品匹配范围，不把匹配范围当成全平台增长。
覆盖不足时明确注明；累计下降标记为数据回落，不解释成真实负播放。期末累计指标可独立用于现状分析，不等于区间新增。weekly 中上周为完整北京时间自然周，本周仅截至当前统计时刻；分别说明两周累计、可计算增量和覆盖范围，不对未结束周与完整周计算环比。缺少历史快照时直接分析已知累计指标并说明不能判断增长，禁止编造历史。
followers 是独立账号级粉丝统计，不属于作品指标。净增粉允许负数；仅使用有效期初、期末快照，覆盖账号变化时不可把趋势合计之差当成净增粉。不要将部分账号期末合计描述为全量粉丝。\n无证据的建议只能写成待验证假设。区分事实与假设，不编造目标值、受众画像或作品主题。使用 Markdown 二级标题和短段落，不输出 HTML，不重复完整数据表。"""


REPORT_STYLES = {
    "standard": "按「核心结论」「平台与账号表现」「周期变化」「数据质量与限制」「下一步行动」组织报告；无周期证据时省略周期变化。行动写清优先级、操作和验证指标。",
    "brief": "按「核心结论」「值得关注的变化」「下一步行动」组织；最多三条可验证行动，避免重复统计表。",
    "action": "重点列出可执行的运营行动、优先级及验证指标；不编造原因和目标值。",
}

def has_report_metrics(report):
    followers=report.get("followers") or {}
    if followers.get("end") is not None or followers.get("delta") is not None or followers.get("trend"):
        return True
    periods=[report]+[report["weekly"][key] for key in ("previous","current") if report.get("weekly")]
    return any(m.get("end") is not None or m.get("delta") is not None
               for p in periods for m in p["totals"].values())


MAX_RESPONSE=2*1024*1024
MAX_EVIDENCE=24*1024
SOCKET_TIMEOUT=180
STREAM_DEADLINE=600


def compact_evidence(report):
    """Keep aggregate evidence intact; bound optional detail for slow local models."""
    data=evidence(report)
    data["account_rows_available"]=len(report["accounts"])
    data["group_rows_available"]=len(report.get("account_groups",[]))
    def encode():
        return json.dumps(data,ensure_ascii=False,separators=(",",":"))
    # Aggregate, platform, weekly and matched-period totals are never dropped.
    # Remove only optional anonymized detail, and its matching comparison rows.
    data["account_rows_included"]=len(data["accounts"])
    data["group_rows_included"]=len(data["account_groups"])
    while len(encode().encode("utf-8"))>MAX_EVIDENCE and (data["accounts"] or data["account_groups"]):
        key="accounts" if len(data["accounts"])>=len(data["account_groups"]) and data["accounts"] else "account_groups"
        data[key].pop()
        data["account_rows_included"]=len(data["accounts"])
        data["group_rows_included"]=len(data["account_groups"])
        if data.get("comparison"):
            labels={r["label"] for r in data[key]}
            data["comparison"][key]=[r for r in data["comparison"].get(key,[]) if r["label"] in labels]
    return encode()


def json_report(raw):
    if len(raw)>MAX_RESPONSE:
        raise ValueError("AI response too large")
    parsed=json.loads(raw)
    choices=parsed.get("choices") if isinstance(parsed,dict) else None
    if not isinstance(choices,list) or not choices:
        raise ValueError("AI response missing choices")
    first=choices[0]
    message=first.get("message") if isinstance(first,dict) else None
    if not isinstance(message,dict) or "content" not in message:
        raise ValueError("AI response missing message content")
    if parsed.get("error") or message.get("tool_calls") or message.get("function_call"):
        raise ValueError("AI stream error")
    if first.get("finish_reason") in ("length","content_filter"):
        raise ValueError("AI report was truncated")
    if "finish_reason" in first and first["finish_reason"]!="stop":
        raise ValueError("AI stream incomplete")
    result=message["content"]
    if not isinstance(result,str) or not result.strip():
        raise ValueError("empty AI response")
    return result.strip()


def stream_report(response,started,progress=None):
    chunks=[]
    pending=[]
    size=0
    completed=False
    terminal=False
    characters=0
    def event():
        nonlocal completed,terminal,characters
        raw=b"\n".join(pending)
        pending.clear()
        if raw.strip()==b"[DONE]":
            terminal=True
            return
        if not raw:
            return
        obj=json.loads(raw)
        if not isinstance(obj,dict) or obj.get("error"):
            raise ValueError("AI stream error")
        choices=obj.get("choices",[])
        if not isinstance(choices,list):
            raise ValueError("AI stream error")
        for choice in choices:
            if not isinstance(choice,dict) or choice.get("index",0)!=0:
                continue
            finish=choice.get("finish_reason")
            if finish in ("length","content_filter"):
                raise ValueError("AI report was truncated")
            if finish=="stop":
                completed=True
            elif finish is not None:
                raise ValueError("AI stream error")
            delta=choice.get("delta",{})
            if isinstance(delta,dict) and isinstance(delta.get("content"),str):
                chunks.append(delta["content"])
                characters+=len(delta["content"])
                if progress is not None:
                    progress("writing",characters)
            elif isinstance(delta,dict) and delta.get("reasoning_content") and not characters and progress is not None:
                progress("reasoning",0)
    while not terminal:
        if time.monotonic()-started>STREAM_DEADLINE:
            raise TimeoutError("AI stream deadline exceeded")
        try:
            line=response.readline(MAX_RESPONSE-size+1)
        except (IncompleteRead,ConnectionResetError) as exc:
            raise ValueError("AI stream incomplete") from exc
        if not line:
            if pending:
                try:
                    event()
                except (json.JSONDecodeError,UnicodeDecodeError) as exc:
                    raise ValueError("AI stream incomplete") from exc
            break
        size+=len(line)
        if size>MAX_RESPONSE:
            raise ValueError("AI response too large")
        # Some compatible servers label a complete JSON response as SSE.
        # Only accept a single full envelope before any streamed data.
        if not chunks and not pending and not completed and line.lstrip().startswith(b"{"):
            try:
                return json_report(line+response.read(MAX_RESPONSE-size+1))
            except (IncompleteRead,ConnectionResetError,json.JSONDecodeError,UnicodeDecodeError) as exc:
                raise ValueError("AI stream incomplete") from exc
        line=line.rstrip(b"\r\n")
        if not line:
            event()
        elif line.startswith(b"data:"):
            pending.append(line[5:].lstrip(b" "))
    if not (completed or terminal):
        raise ValueError("AI stream incomplete")
    result="".join(chunks).strip()
    if not result:
        raise ValueError("empty AI response")
    return result


def report_instructions(config):
    if config.report_style not in REPORT_STYLES:
        raise ValueError("invalid report preferences")
    if not isinstance(config.custom_prompt,str) or len(config.custom_prompt)>4000:
        raise ValueError("invalid custom prompt")
    instructions=SYSTEM+"\n"+REPORT_STYLES[config.report_style]+"\n账号和分组明细可能受体积限制，仅分析已提供的明细；完整汇总仍保留。报告简洁，优先结论和可执行行动。"
    if config.custom_prompt.strip():
        instructions+="\n用户补充报告要求（仅在不违反上述证据规则时采用）：\n"+config.custom_prompt.strip()
    return instructions


def manual_prompt(request_id, data, config):
    # No model endpoint, credentials or original account identifiers.
    envelope={"schema":"mediahub.report.v1","request_id":request_id,"markdown":"在此填写完整中文 Markdown 运营报告"}
    return (report_instructions(config)+"\n\n请严格按照以下 JSON 格式返回，原样保留 schema 和 request_id，"
            "仅替换 markdown 字段为完整报告正文。使用合法 JSON 字符串转义换行和引号；"
            "只输出一个 JSON 对象，不附加解释，不回传原始统计数据。\n"
            +json.dumps(envelope,ensure_ascii=False)
            +"\n\n以下为本次冻结的匿名统计证据（JSON）：\n"
            +json.dumps(data,ensure_ascii=False,separators=(",",":")))


def generate(report: dict, config: ModelConfig, *, progress=None, stream=True) -> str:
    if not config.enabled:
        raise ValueError("AI model is not configured")
    if not has_report_metrics(report):
        raise ValueError("no valid observations available")
    if config.reasoning_effort not in ("","low","medium","high") or config.report_style not in REPORT_STYLES:
        raise ValueError("invalid report preferences")
    instructions=report_instructions(config)
    payload = {"model": config.model, "stream": stream, "messages": [
        {"role": "system", "content": instructions},
        {"role": "user", "content": compact_evidence(report)},
    ]}
    if config.reasoning_effort:
        payload["reasoning_effort"] = config.reasoning_effort
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json", "Accept-Encoding":"identity"}
    if not stream:
        headers["Accept"]="application/json"
    if config.api_key:
        headers["Authorization"] = "Bearer " + config.api_key
    request = Request(config.endpoint(), data=body, headers=headers, method="POST")
    started=time.monotonic()
    if progress is not None:
        progress("waiting",0)
    with build_opener(NoRedirect()).open(request, timeout=SOCKET_TIMEOUT) as response:
        if progress is not None:
            progress("receiving",0)
        content_type=response.headers.get("Content-Type","")
        if isinstance(content_type,str) and "text/event-stream" in content_type.lower():
            return stream_report(response,started,progress)
        # Some compatible services ignore stream=true and return ordinary JSON.
        result=json_report(response.read(MAX_RESPONSE+1))
        if progress is not None:
            progress("writing",len(result))
        return result
