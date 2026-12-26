"""Local reporting. No model, credentials, inbox contents or remote prompts."""
from datetime import datetime, timedelta, timezone
import re
import sqlite3
from . import catalog

MODEL="本地自动报告"
ZONE=timezone(timedelta(hours=8))
NAMES={"douyin":"抖音","xhs":"小红书","kuaishou":"快手","shipinhao":"视频号","tiktok":"TikTok"}
FIELDS=(("plays","播放"),("likes","点赞"),("comments","评论"),("favorites","收藏"),("shares","分享"))
TOPICS=(("询价",r"多少钱|什么价|价格|报价|怎么卖|售价","客服可按型号说明价格和安装费用"),
        ("夜视拖影",r"拖影|夜视|夜间效果","下期用移动人物和车辆实拍展示夜间效果"),
        ("软件广告",r"广告|弹窗","请产品团队核查广告出现的位置和频率"),
        ("网络与费用",r"4[gG]|流量费|年费","补充网络要求和长期使用费用"),
        ("安装条件",r"安装|布线|网线|供电","列清安装距离、供电方式和所需配件"),
        ("耐用性",r"耐用|寿命|质保","补充长期使用和售后保障说明"))


def plain(value,limit=46):
    text=" ".join(str(value or "").split())
    text=re.sub(r"https?://\S+|(?<!\d)1\d{10}(?!\d)","［已隐藏］",text)
    text=re.sub(r"[<>*#\[\]\x00-\x1f]","",text)
    return text[:limit]+("…" if len(text)>limit else "")


def num(value,unit=""):
    return f"{value:,}{unit}" if type(value) in (int,float) else "未核实"


def period(report):
    start,end=(datetime.fromisoformat(report[k]).astimezone(ZONE) for k in ("start","end"))
    last=end-timedelta(microseconds=1)
    days=(last.date()-start.date()).days+1
    name="日报" if days==1 else "周报" if days==7 else "月报" if start.day==1 and days>=28 and days<=31 else "运营报告"
    return start,end,last,name


def scope(report):
    result={}
    for a in report.get("accounts",[])+report.get("followers",{}).get("accounts",[]):
        key=(a["platform"],str(a["account_id"]))
        result.setdefault(key,{}).update(a)
    return result


def published(source,start,end,accounts):
    if not accounts:
        return []
    try:
        rows=catalog.rows(source,"""SELECT platform,account_id,item_id,"desc" title,create_time,fetched_at,
             play_count plays,like_count likes,comment_count comments,collect_count favorites,share_count shares
             FROM accountwork WHERE create_time>=? AND create_time<? ORDER BY create_time DESC,id DESC""",
             (start.timestamp(),end.timestamp()))
    except sqlite3.OperationalError as exc:
        if "no such" not in str(exc):
            raise
        return []
    seen=set()
    out=[]
    for w in rows:
        key=(w["platform"],str(w["account_id"]))
        identity=(*key,str(w["item_id"]))
        if key not in accounts or identity in seen:
            continue
        seen.add(identity)
        w["key"]=key
        for field,_ in FIELDS:
            if type(w[field]) is not int or w[field]<=0 or (field=="plays" and key[0]=="xhs"):
                w[field]=None  # upstream default zero is not an observation
        out.append(w)
    return out


def feedback(source,key,rows,start,end):
    if not rows:
        return "暂无可核实的当期作品评论。"
    totals={}
    # Comments carry no account key. Exclude shared IDs and watchlist rows.
    try:
        comments=catalog.rows(source,"""SELECT c.aweme_id,c.text FROM commentrecord c
          WHERE c.platform=? AND c.watch_id=0 AND c.create_time>=? AND c.create_time<?
          AND EXISTS(SELECT 1 FROM accountwork w WHERE w.platform=c.platform AND w.item_id=c.aweme_id AND CAST(w.account_id AS TEXT)=?)
          AND NOT EXISTS(SELECT 1 FROM accountwork w WHERE w.platform=c.platform AND w.item_id=c.aweme_id AND CAST(w.account_id AS TEXT)<>?)
          ORDER BY c.create_time DESC LIMIT 2000""",(key[0],start.timestamp(),end.timestamp(),key[1],key[1]))
    except sqlite3.OperationalError:
        return "评论明细待补采。"
    works={str(w["item_id"]):plain(w["title"],18) for w in rows}
    for comment in comments:
        title=works.get(str(comment["aweme_id"]))
        if not title:
            continue
        for topic,pattern,action in TOPICS:
            if re.search(pattern,comment["text"] or ""):
                totals.setdefault(topic,(title,action))
    return "。".join(f"《{title}》有用户关注{topic}，{action}" for topic,(title,action) in list(totals.items())[:5])+"。" if totals else "当期评论样本不足，暂不归纳用户诉求。"


def advice(w):
    if (w.get("bounce_pct") or 0)>=40:
        return "前 2 秒流失较高，建议开场直接展示测试条件和结果。"
    if re.search("夜视|夜间|晚上|补光|天光",w["title"] or ""):
        return "建议把移动画面和明暗对比前置，再解释参数。"
    if re.search("网线|布线|安装",w["title"] or ""):
        return "建议沿用现场问题开场，补充距离、成本和施工过程。"
    if w.get("comments"):
        return "可从评论中选取具体问题，制作后续答疑。"
    return ""


def reading_note(readings):
    times=[]
    values=[]
    for obs in readings.values():
        if type(obs.get("end")) is not int:
            continue
        values.append(obs["end"])
        try:
            at=datetime.fromisoformat(obs["end_at"].replace("Z","+00:00"))
            if at.tzinfo:
                times.append(at.astimezone(ZONE))
        except (KeyError,AttributeError,TypeError,ValueError):
            pass
    if not values:
        return "本期没有可核实的阅读快照。"
    stamp="采集时间未核实"
    if len(times)==len(values):
        first,last=(t.strftime("%Y-%m-%d %H:%M") for t in (min(times),max(times)))
        stamp="采集于 "+first+(" 至 "+last if first!=last else "")+"（北京时间）"
    return f"阅读快照覆盖 {len(values)}/{len(readings)} 篇，累计阅读小计 {sum(values):,} 次。{stamp}，不代表本期新增阅读。"


def rolling_note(snapshot):
    """Format a point-in-time reference without affecting calendar math."""
    if not isinstance(snapshot,dict) or type(snapshot.get("checked")) is not int:
        return ""
    fields=snapshot.get("fields",{})
    values=[]
    for key,label in (("plays","播放"),("visits","主页访问"),("likes","点赞"),
                      ("comments","评论"),("shares","分享"),("net_followers","净增粉丝")):
        value=fields.get(key)
        if type(value) is int:
            rendered=num(value)
        elif isinstance(value,str) and re.fullmatch(r"[+\-−]?\d{1,5}(?:\.\d{1,4})?万",value):
            rendered="约 "+value
        else:
            continue
        if key=="plays" and type(fields.get("plays_change")) is int:
            rendered+=f"（较前 7 日{fields['plays_change']:+,}）"
        values.append(label+" "+rendered)
    if not values:
        return ""
    stamp=datetime.fromtimestamp(snapshot["checked"],ZONE).strftime("%Y-%m-%d %H:%M")
    return f"账号首页近 7 天快照（北京时间 {stamp} 采集，仅供参考，不计入本期合计）  "+"，".join(values)+"。"


def generate(report,wb):
    from .report_insights import snapshot
    start,end,last,kind=period(report)
    accounts=scope(report)
    works=published(wb.source,start,end,accounts)
    title="多账号" if len(accounts)>1 else "账号"
    def label(key):
        return plain(accounts[key].get("account_name") or "账号 "+key[1])+NAMES.get(key[0],key[0])+"账号"
    if len(accounts)==1:
        title=label(next(iter(accounts)))
    date=lambda t:f"{t.year} 年 {t.month} 月 {t.day} 日"
    lines=["# "+title+kind,"统计周期（北京时间）  "+date(start)+" 至 "+date(last)]
    aligned=not any((start.hour,start.minute,start.second,start.microsecond,end.hour,end.minute,end.second,end.microsecond))
    if not aligned:
        lines[1]=f"统计周期（北京时间）  {start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}（不含结束时刻）"
    if start.year==1970:
        lines[1]="统计周期  全部已收录作品，截至 "+date(last)
    if not accounts:
        lines.append("当前范围没有可核实的账号，请检查账号选择和同步状态。")
    for key,acc in accounts.items():
        rows=[w for w in works if w["key"]==key]
        if len(accounts)>1:
            lines.append("## "+label(key))
        home,details,note=snapshot(wb,key,start,last)
        if not aligned:
            home={}
        if key[0]=="xhs":
            readings={str(v["item_id"]):v.get("metrics",{}).get("reads",{})
                      for v in report.get("works",[]) if (v["platform"],str(v["account_id"]))==key}
        for w in rows:
            w.update(details.get(str(w["item_id"]),{}))
        collabs=[w for w in rows if w.get("co_created") is True]
        conclusion=f"本期已收录 {len(rows)} 条新发布作品" if rows else "暂未查到本期新发布作品，待核实发布覆盖情况"
        if collabs:
            conclusion+=f"，其中已确认共创 {len(collabs)} 条"
        elif rows and key[0]=="douyin" and any(w.get("co_created") is None for w in rows):
            conclusion+="，共创归属尚未完全核实"
        if "plays" in home:
            conclusion+="。账号首页播放 "+num(home["plays"]," 次")
        if collabs and all(w.get("plays") is not None for w in collabs):
            total=sum(w["plays"] for w in collabs)
            conclusion+="。已确认共创作品累计播放 "+num(total," 次")
            if "plays" in home:
                conclusion+="，按相加口径参考 "+num(home["plays"]+total," 次")+"（时间范围不同且可能重叠，不能作为去重总播放）"
        lines+=["### 汇报结论",conclusion+"。","### 账号表现"]
        if key[0]=="xhs":
            lines.append(reading_note(readings))
        if note:
            if not aligned:
                lines.append("所选时段未覆盖完整自然日，仅使用作品明细。")
            lines.append(note)
        data=[]
        if key[0]=="douyin" and not home:
            data.append("所选周期的账号首页数据未核实")
        elif key[0]=="douyin":
            for field,name in (("plays","首页播放"),("visits","主页访问"),("likes","点赞"),("comments","评论"),("shares","分享")):
                data.append(name+" "+num(home.get(field)))
            change=home.get("plays_change")
            if change is not None:
                data[0]+=f"（较前 7 日{change:+,}）"
        fans=home.get("net_followers",acc.get("delta"))
        data.append(("净减粉丝 " if fans is not None and fans<0 else "净增粉丝 ")+num(abs(fans) if fans is not None else None," 人"))
        lines.append("，".join(data)+"。")
        changes=[]
        for field,name in (("reads","阅读"),)+FIELDS:
            obs=acc.get("metrics",{}).get(field,{})
            if obs.get("delta") is not None:
                changes.append(f"{name} {obs['delta']:+,}（覆盖 {obs['covered']}/{obs['total']}）")
        if changes:
            lines.append("作品快照区间变化  "+"，".join(changes)+"。")
        if rows:
            lines+=["### 作品表现","以下为截至采集时的累计值，可能包含周期结束后的增长。账号首页数据与单条作品口径不同。"]
        if key[0]=="douyin" and rows:
            totals=[]
            for field,name in FIELDS:
                known=[w[field] for w in rows if type(w.get(field)) is int]
                if known:
                    coverage="" if len(known)==len(rows) else f"（覆盖 {len(known)}/{len(rows)} 条）"
                    totals.append(name+" "+num(sum(known))+coverage)
            if totals:
                lines.append("本期新发作品累计小计  "+"，".join(totals)+"。")
        for w in rows[:30]:
            heading=plain(w["title"]) or "未命名作品"
            parts=[]
            for field,name in FIELDS:
                if field=="plays" and key[0]=="xhs":
                    parts.append("阅读快照 "+num(readings.get(str(w["item_id"]),{}).get("end")))
                    continue
                parts.append(name+" "+num(w.get(field)))
            if key[0]=="douyin":
                for field,name,unit in (("followers","涨粉"," 人"),("dou_plus","DOU+ 播放"," 次")):
                    if field in w or field=="dou_plus":
                        parts.append(name+" "+num(w.get(field),unit))
                for field,name,unit in (("completion_pct","完播率","%"),("average_seconds","平均播放时长"," 秒"),("bounce_pct","2 秒跳出率","%")):
                    if field in w:
                        parts.append(name+" "+num(w[field],unit))
            lines+=["#### 《"+heading+"》"+(" · 共创" if w.get("co_created") else ""),"，".join(parts)+"。"+advice(w)]
        if len(rows)>30:
            lines.append(f"本节展示最近 30 条，另有 {len(rows)-30} 条可在作品明细查看。")
        lines+=["### 评论反馈",feedback(wb.source,key,rows,start,end)]
    lines.append("数据说明  未核实项不按零计算。补采只能更新当前可见数据，不能倒推历史首页数据。")
    return "\n\n".join(lines)
