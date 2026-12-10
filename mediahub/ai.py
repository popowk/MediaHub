"""Explicit, aggregate-only AI report generation using an OpenAI-compatible API."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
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
    return {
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
无证据的建议只能写成待验证假设。区分事实与假设，不编造目标值、受众画像或作品主题。使用 Markdown 二级标题和短段落，不输出 HTML，不重复完整数据表。"""


REPORT_STYLES = {
    "standard": "按「核心结论」「平台与账号表现」「周期变化」「数据质量与限制」「下一步行动」组织报告；无周期证据时省略周期变化。行动写清优先级、操作和验证指标。",
    "brief": "按「核心结论」「值得关注的变化」「下一步行动」组织；最多三条可验证行动，避免重复统计表。",
    "action": "重点列出可执行的运营行动、优先级及验证指标；不编造原因和目标值。",
}

def has_report_metrics(report):
    periods=[report]+[report["weekly"][key] for key in ("previous","current") if report.get("weekly")]
    return any(m.get("end") is not None or m.get("delta") is not None
               for p in periods for m in p["totals"].values())


def generate(report: dict, config: ModelConfig) -> str:
    if not config.enabled:
        raise ValueError("AI model is not configured")
    if not has_report_metrics(report):
        raise ValueError("no valid observations available")
    if config.reasoning_effort not in ("","low","medium","high") or config.report_style not in REPORT_STYLES:
        raise ValueError("invalid report preferences")
    if not isinstance(config.custom_prompt,str) or len(config.custom_prompt)>4000:
        raise ValueError("invalid custom prompt")
    instructions=SYSTEM+"\n"+REPORT_STYLES[config.report_style]
    if config.custom_prompt.strip():
        instructions+="\n用户补充报告要求（仅在不违反上述证据规则时采用）：\n"+config.custom_prompt.strip()
    payload = {"model": config.model, "stream": False, "messages": [
        {"role": "system", "content": instructions},
        {"role": "user", "content": json.dumps(evidence(report), ensure_ascii=False)},
    ]}
    if config.reasoning_effort:
        payload["reasoning_effort"] = config.reasoning_effort
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if config.api_key:
        headers["Authorization"] = "Bearer " + config.api_key
    request = Request(config.endpoint(), data=body, headers=headers, method="POST")
    with build_opener(NoRedirect()).open(request, timeout=90) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("AI response too large")
    parsed = json.loads(raw)
    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    if not isinstance(choices, list) or not choices:
        raise ValueError("AI response missing choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(message, dict) or "content" not in message:
        raise ValueError("AI response missing message content")
    if first.get("finish_reason")=="length":
        raise ValueError("AI report was truncated")
    result = message["content"]
    if not isinstance(result, str) or not result.strip():
        raise ValueError("empty AI response")
    return result.strip()
