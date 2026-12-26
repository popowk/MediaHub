"""Parse labels from the visible statistics panel of an already identified Douyin page.

Callers select the authorized account and, for detail, the exact work. These pure
functions neither identify an account/work from its title nor fetch page data.
"""

import re
import unicodedata
from datetime import date


_LABELS = {
    "plays": ("播放量", "作品播放量", "视频播放量", "播放次数"),
    "visits": ("主页访问量", "主页访问次数"),
    "likes": ("作品点赞","点赞量", "点赞数", "获赞数"),
    "comments": ("作品评论","评论量", "评论数"),
    "shares": ("作品分享","分享量", "分享数", "分享次数"),
    "favorites": ("作品收藏","收藏量", "收藏数"),
    "followers": ("新增粉丝", "新增粉丝数", "涨粉量", "涨粉数"),
    "net_followers": ("净增粉丝", "净增粉丝数", "净增粉丝量"),
    "average_seconds": ("平均播放时长", "平均观看时长", "平均播放时长(秒)", "平均观看时长(秒)",
                        "平均播放时长(s)", "平均观看时长(s)"),
    "completion_pct": ("完播率", "视频完播率", "作品完播率", "完播率(%)"),
    "bounce_pct": ("2秒跳出率", "2s跳出率", "2秒跳出率(%)", "2s跳出率(%)"),
    "dou_plus": ("DOU+播放量", "DOU+播放次数", "DOU+带来播放量", "DOU+带来的播放量",
                 "DOU+带来播放次数", "DOU+带来的播放次数", "DOU+ 带来的播放次数", "DOU+ 带来的播放量"),
    "co_created": ("是否共创", "是否共创作品", "共创状态", "作品类型"),
    "plays_change": ("播放量较前7日", "播放量较前7日增减", "较前7日增减播放",
                     "较前7日增减播放量", "较前7日播放量变化"),
}
_HOME = {"plays", "visits", "likes", "comments", "shares", "followers", "favorites",
         "net_followers", "plays_change"}
_DETAIL = set(_LABELS) - {"net_followers", "plays_change"}
QUALITY = ("average_seconds", "completion_pct", "bounce_pct")
TRAFFIC = (*QUALITY, "dou_plus")
_COUNT = r"(?:0|[1-9]\d{0,17}|[1-9]\d{0,2}(?:,\d{3}){1,5})"
_DATE = r"(?:(\d{4})[-./年])?(\d{1,2})[-./月](\d{1,2})日?"
_RANGE = re.compile(_DATE + r"\s*(?:至|到|~|–|—|-)\s*" + _DATE)
_DATE_PREFIX = re.compile(r"^(?:(?:日期范围|时间范围|统计周期|数据周期|统计日期|数据时间|日期)\s*:?\s*)?")


def _lines(text):
    if not isinstance(text, str):
        return []
    result=[]
    for raw in unicodedata.normalize("NFKC", text).splitlines():
        line=" ".join(re.sub(r"[\u200b-\u200d\ufeff]", "", raw).split())
        if line:
            result.append(re.sub(r"^2\s*([sS秒])\s*跳出率",r"2\1跳出率",line))
    return result


def _date_matches(lines, start_date, end_date):
    try:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except (ValueError, TypeError):
        return False
    if start.isoformat() != start_date or end.isoformat() != end_date or start > end:
        return False
    found = False
    for i, line in enumerate(lines):
        value = _DATE_PREFIX.sub("", line, count=1)
        if re.fullmatch(_DATE, value) and i + 2 < len(lines) and lines[i + 1] in ("至", "到", "~", "-", "—", "–"):
            value = " ".join((value, lines[i + 1], lines[i + 2]))
        match = _RANGE.fullmatch(value)
        if not match:
            continue
        y, m, d, ry, rm, rd = match.groups()
        if i and re.fullmatch(r"(?:对比|比较)(?:日期|周期|区间|时间范围)?[:：]?", lines[i - 1]):
            continue
        if not y:
            return False
        try:
            period = (date(int(y), int(m), int(d)), date(int(ry or y), int(rm), int(rd)))
        except ValueError:
            return False
        if period != (start, end):
            return False
        found = True
    return found


def _value(key, raw):
    value = raw.strip().replace("−", "-")
    if key == "co_created":
        return {"是": True, "否": False, "已共创": True, "共创作品": True,
                "非共创作品": False}.get(value)
    if key == "average_seconds":
        clock=re.fullmatch(r"(\d{1,3}):([0-5]\d)",value)
        if clock:
            return int(clock[1])*60+int(clock[2])
        value=re.sub(r"\s*[sS]$","秒",value)
        match = re.fullmatch(r"(?:(\d{1,5})\s*分(?:钟)?\s*)?(\d{1,7}(?:\.\d{1,4})?)\s*秒", value)
        if not match:
            return None
        minutes, seconds = match.groups()
        if minutes and float(seconds) >= 60:
            return None
        return int(minutes or 0) * 60 + float(seconds)
    if key in ("completion_pct", "bounce_pct"):
        match = re.fullmatch(r"(\d{1,3}(?:\.\d{1,6})?)\s*%", value)
        if match and float(match[1]) <= 100:
            return float(match[1])
        return None
    if key=="dou_plus":
        value=re.sub(r"\s*次(?:\s*播放(?:量)?)?$","",value)
    elif key in ("plays","visits","likes","comments","shares","favorites"):
        value=re.sub(r"\s*次$","",value)
    elif key in ("followers","net_followers"):
        value=re.sub(r"\s*人$","",value)
    sign = r"[+-]?" if key in ("net_followers", "plays_change") else ""
    if not re.fullmatch(sign + _COUNT, value, re.ASCII):
        return None
    if key == "plays_change" and value != "0" and value[:1] not in "+-":
        return None
    return int(value.replace(",", ""))


def _labeled_value(key, label, raw):
    if re.fullmatch(r"\d{1,7}(?:\.\d{1,4})?", raw):
        if key=="average_seconds" and label.casefold().endswith(("(秒)","(s)")):
            raw+="秒"
        elif key in ("completion_pct","bounce_pct") and label.endswith("(%)"):
            raw+="%"
    return _value(key,raw)


def _paid_count(raw):
    # The source may say either “带来 N 次播放” or “播放量 N 次”.
    # Do not accept an unqualified count, spend, percentage or rounded value.
    match=re.fullmatch(r"(?:(?:带来|贡献|获得|新增)\s*)?("+_COUNT+r")\s*次\s*播放(?:量)?",raw,re.ASCII)
    if not match:
        match=re.fullmatch(r"(?:播放量|播放次数)\s*:?\s*("+_COUNT+r")\s*次?",raw,re.ASCII)
    return _value("dou_plus",match[1]) if match else None


def _extract(lines, keys, cards=(), conflicts=None):
    labels = {label.casefold(): key for key in keys for label in _LABELS[key]}
    pattern = re.compile(r"(" + "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
                         + r")(?:(?:\s*:\s*|\s+|(?=[+\-−\d]))(.*))?", re.IGNORECASE)
    seen = _card_fields(cards,keys)
    paired=set(seen)
    for i, line in enumerate(lines):
        if "dou_plus" in keys:
            # The extra-traffic card may split the source, value and unit
            # into several visible lines. A spend or a percentage is not a play count.
            paid=re.fullmatch(r"(?:额外流量\s*[:：]?\s*)?DOU\s*\+\s*投放\s*:?\s*(.*)",line,re.I)
            if paid:
                if not paid[1] and "dou_plus" in paired:
                    continue
                raw=paid[1] or (lines[i+1] if i+1<len(lines) else "")
                following=i+(1 if paid[1] else 2)
                if following<len(lines) and re.fullmatch(_COUNT,raw,re.ASCII) and lines[following] in ("次播放","次播放量"):
                    raw+=lines[following]
                value=_paid_count(raw)
                if value is not None:
                    seen.setdefault("dou_plus",set()).add(value)
        match = pattern.fullmatch(line)
        if not match:
            continue
        key = labels[match[1].casefold()]
        raw = match[2]
        value_index = i
        if not raw:
            # For a structured card use its own number. In a reversed layout
            # the next line is often the value of a different card.
            if key in paired:
                continue
            value_index += 1
            raw = lines[value_index] if value_index < len(lines) else ""
        # The creator app can put the numeric value and its unit in
        # different block elements. Never guess units from the magnitude.
        if key in TRAFFIC and re.fullmatch(r"[\d,.]+",raw) and value_index+1<len(lines):
            if lines[value_index+1] in ("%","秒","s","S","次播放"):
                value_index+=1
                raw+=lines[value_index]
        parsed = _labeled_value(key, match[1], raw)
        if key in paired and parsed is None and raw.strip().endswith("万"):
            continue
        seen.setdefault(key, set()).add(parsed)
        if key == "plays" and "plays_change" in keys and parsed is not None and value_index + 1 < len(lines):
            following = lines[value_index + 1]
            comparison = re.fullmatch(r"较前7日(?:\s*:\s*|\s+)([+\-−]\S+|0)", following)
            if comparison:
                seen.setdefault("plays_change", set()).add(_value("plays_change", comparison[1]))
            elif following == "较前7日" and value_index + 2 < len(lines):
                seen.setdefault("plays_change", set()).add(_value("plays_change", lines[value_index + 2]))
    if conflicts is not None:
        conflicts.update(k for k,v in seen.items() if k in TRAFFIC and len(v-{None})>1)
    return {key: next(iter(values)) for key, values in seen.items() if len(values) == 1 and None not in values}


def home(text, start_date, end_date):
    """Read an account overview only when its explicit displayed period matches both ISO dates."""
    lines = _lines(text)
    if any(re.search(r"(?:近|最近|过去)\s*\d+\s*[天日]",s) for s in lines):
        return {}
    return _extract(lines, _HOME) if _date_matches(lines, start_date, end_date) else {}


def _competing_period(lines):
    # A comparison such as "+12.5%" and a compact value like "1.2万" are
    # not calendar hints. Keep rejecting unqualified dates and date ranges.
    for line in lines:
        if re.search(r"(?:近|过去|最近)\s*\d+\s*[天日]|本周|上周|昨日|昨天|今日|本月|上月",line):
            return True
        if _RANGE.search(line) or re.search(r"\d{4}[-./年]\d{1,2}[-./月]\d{1,2}",line):
            return True
        if re.search(r"(?<![\d+\-−])\d{1,2}[-./月]\d{1,2}(?![\d%万亿秒s])",line):
            return True
    return False


def selected_home(text):
    """Caller has verified the current calendar preset on this statistics panel."""
    lines=_lines(text)
    # Any competing dates need verification via home(), not an inferred year.
    if _competing_period(lines):
        return {}
    return _extract(lines,_HOME)


def detail(text):
    """Read exact visible counts, seconds, percentages (0–100), and explicit co-creation status."""
    return _extract(_lines(text), _DETAIL)

def panel_labels(is_home):
    keys=_HOME if is_home else set(TRAFFIC)
    labels=[label for k in keys for label in _LABELS[k]]
    if not is_home:
        labels.append("DOU+投放")
    return sorted(set(labels))


def _card_fields(cards, keys):
    """Read one value per small visible element, including value-before-label cards."""
    if not cards:
        return {}
    labels={label.replace(" ","").casefold():key for key in keys for label in _LABELS[key]}
    seen={}
    for label,card in cards:
        name="".join(_lines(label)).replace(" ","").casefold()
        text="".join(_lines(card)).replace(" ","").casefold()
        paid=name=="dou+投放" and "dou_plus" in keys
        key="dou_plus" if paid else labels.get(name)
        if not key or not name or text.count(name)!=1 or len(text)>120:
            continue
        if paid:
            text=text.removeprefix("额外流量").lstrip(":")
        # Ignore only a separately labelled comparison, never a second
        # unlabelled value, cost, incomplete duration or another metric.
        parts=re.split(r"(?:较前7[天日]|较昨日|较上周|环比|对比7日)",text,maxsplit=1)
        head=parts[0]
        if head.startswith(name):
            raw=head[len(name):].lstrip(":")
        elif head.endswith(name):
            raw=head[:-len(name)]
        else:
            continue
        value=_paid_count(raw) if paid else _labeled_value(key,name,raw)
        if value is not None:
            seen.setdefault(key,set()).add(value)
            if key=="plays" and len(parts)==2 and "较前7日" in text:
                change=_value("plays_change",parts[1].lstrip(":"))
                if change is not None:
                    seen.setdefault("plays_change",set()).add(change)
        elif key in _HOME and re.fullmatch(r"[+\-−]?\d{1,5}(?:\.\d{1,4})?万",raw):
            # Preserve the displayed precision. Never use a rounded amount
            # in an exact sum or in place of a weekly account total.
            if key=="net_followers" or raw[0].isdigit():
                seen.setdefault(key,set()).add(raw)
    return seen


def overview_panel(probe, first, last, preset):
    """Keep a rolling account snapshot separate from exact calendar metrics."""
    text=probe.get("text","")
    lines=_lines(text)
    cards=probe.get("cards",[])
    if not lines:
        return {},{}
    if _date_matches(lines,first,last):
        if any(re.search(r"(?:近|最近|过去)\s*\d+\s*[天日]",s) for s in lines):
            return {},{}
        fields=_extract(lines,_HOME,cards)
        return {k:v for k,v in fields.items() if type(v) is int},{}
    marker=probe.get("period","")
    if not marker:
        return {},{}
    remaining=[line for line in lines if line.replace(" ","")!=marker]
    if _competing_period(remaining):
        return {},{}
    fields=_extract(remaining,_HOME,cards)
    if marker==preset and probe.get("selected") is True:
        return {k:v for k,v in fields.items() if type(v) is int},{}
    if not re.fullmatch(r"(?:近|过去|最近)7[天日]",marker):
        return {},{}
    if "plays" not in fields or not {"visits","net_followers","likes","comments","shares"}.intersection(fields):
        return {},{}
    if (probe.get("window")==[first,last] and _date_matches([first+"至"+last],first,last)
            and (date.fromisoformat(last)-date.fromisoformat(first)).days==6):
        exact={k:v for k,v in fields.items() if type(v) is int}
        if "plays" in exact:
            return exact,{}
    return {},fields


def traffic_cards(text, cards, conflicts=None):
    return _extract(_lines(text),_DETAIL,cards,conflicts)

