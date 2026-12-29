"""Local reporting. Only aggregate comment topics leave the local database."""
from contextlib import closing
from pathlib import Path
from datetime import datetime, timedelta, timezone
import re
import sqlite3
from . import catalog, channels_publication
from .comment_inbox import COMMENT_EVENTS
from .metrics import publication_state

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


def _work_status(source):
    columns={row["name"] for row in catalog.rows(source,"PRAGMA table_info(accountwork)")}
    return "status" if "status" in columns else "'' AS status"


def published(source,start,end,accounts):
    if not accounts:
        return []
    try:
        rows=catalog.rows(source,f"""SELECT platform,account_id,item_id,"desc" title,create_time,fetched_at,{_work_status(source)},
             play_count plays,like_count likes,comment_count comments,collect_count favorites,share_count shares
             FROM accountwork WHERE create_time>0 AND create_time>=? AND create_time<? ORDER BY create_time DESC,id DESC""",
             (start.timestamp(),end.timestamp()))
    except sqlite3.OperationalError as exc:
        if "no such" not in str(exc):
            raise
        return []
    seen=set()
    out=[]
    holds=channels_publication.legacy(source,accounts)
    for w in rows:
        key=(w["platform"],str(w["account_id"]))
        if key[0]=="shipinhao" and (key[1],w["item_id"]) in holds:
            continue
        identity=(*key,str(w["item_id"]))
        if key not in accounts or identity in seen:
            continue
        if not str(w["item_id"] or "").strip() or publication_state(w["create_time"],w["status"],w["fetched_at"])!="published":
            continue
        seen.add(identity)
        w["key"]=key
        for field,_ in FIELDS:
            if type(w[field]) is not int or w[field]<=0 or (field=="plays" and key[0]=="xhs"):
                w[field]=None  # upstream default zero is not an observation
        out.append(w)
    return out


def _inventory(source,accounts):
    # Latest library values are independent of a historical reporting period.
    # Keep the full identity when matching older works to new comments.
    result={k:{} for k in accounts}
    try:
        works=catalog.rows(source,f"""SELECT platform,account_id,item_id,"desc" title,create_time,
            fetched_at,{_work_status(source)},play_count,like_count,comment_count
            FROM accountwork ORDER BY fetched_at DESC,id DESC""")
    except sqlite3.OperationalError as exc:
        if "no such" not in str(exc):
            raise
        return result
    holds=channels_publication.legacy(source,accounts)
    owners={}
    for work in works:
        key=work["platform"],str(work["account_id"])
        item=str(work["item_id"] or "").strip()
        if not item:
            continue
        owners.setdefault((key[0],item),set()).add(key[1])
        if key in result and item not in result[key]:
            work["state"]=publication_state(work["create_time"],work["status"],work["fetched_at"])
            if key[0]=="shipinhao":
                work["state"]=holds.get((key[1],item),work["state"])
            result[key][item]=work
    for key,library in result.items():
        for item,work in library.items():
            work["unique"]=len(owners[key[0],item])==1
    return result


def _ks_supplement(store,libraries,works):
    """Overlay newer, explicitly observed fields, never the unreturned metrics."""
    if not store or not any(k[0]=="kuaishou" for k in libraries):
        return
    columns={"plays":"play_count","likes":"like_count","comments":"comment_count",
             "shares":"share_count","favorites":"collect_count"}
    published_rows={(w["key"],str(w["item_id"])):w for w in works}
    with closing(store.connect()) as db:
        for key,library in libraries.items():
            if key[0]!="kuaishou" or not library:
                continue
            for item,state in db.execute("""SELECT item_id,state FROM work_publication
                    WHERE platform='kuaishou' AND account_id=? AND state IN ('creator_scheduled','creator_cancelled')""",(key[1],)):
                if item in library:
                    library[item]["state"]=state
            for item,metric,stamp,value in db.execute("""SELECT item_id,metric,max(observed_at),value
                    FROM observation WHERE platform='kuaishou' AND account_id=? AND source='ks_creator_partial'
                    AND value IS NOT NULL GROUP BY item_id,metric""",(key[1],)):
                row=library.get(item)
                if not row or metric not in columns or row["state"] not in ("published","undated"):
                    continue
                if row["fetched_at"]:
                    try:
                        fetched=datetime.fromisoformat(str(row["fetched_at"]))
                        if not fetched.tzinfo:
                            fetched=fetched.replace(tzinfo=timezone.utc)
                        if datetime.fromisoformat(stamp)<=fetched:
                            continue
                    except (TypeError,ValueError):
                        continue
                row[columns[metric]]=value
                if (key,item) in published_rows:
                    published_rows[key,item][metric]=value


def _library_notes(key,library,acc,excluded):
    lines=[]
    pending=sum(w["state"]=="scheduled" for w in library.values())
    if pending:
        lines.append(f"当前预约待发布 {pending} 条，单独列示，不计入作品数和各项指标。")
    unconfirmed=sum(w["state"]=="unconfirmed" for w in library.values())
    if unconfirmed:
        lines.append(f"发布待核实 {unconfirmed} 条，确认实际发布时间后才计入。")
    if key[0]!="kuaishou":
        return lines
    if excluded:
        extra=[]
        if excluded["pending"]:
            extra.append(f"预约待发布 {excluded['pending']} 条")
        if excluded["unverified"]:
            extra.append(f"编号或作品数据待核实 {excluded['unverified']} 行")
        if extra:
            when=datetime.fromtimestamp(excluded["checked"],ZONE)
            lines.append(f"快手创作者平台最近同步（{when:%m 月 %d 日 %H:%M}）另有"+"，".join(extra)+"，均未计入本次同步的作品指标。")
    endpoint=acc.get("metrics",{}).get("plays",{})
    if type(endpoint.get("end")) is int:
        lines.append("截至期末的快手累计播放 "+num(endpoint["end"]," 次")+
                     f"（快照覆盖 {endpoint.get('end_covered',0)}/{endpoint.get('total',0)} 条）。")
    visible=[w for w in library.values() if w["state"] in ("published","undated")]
    if not visible:
        return lines
    parts=[]
    for field,name in (("play_count","播放"),("like_count","点赞"),("comment_count","平台评论数")):
        values=[w[field] for w in visible if type(w[field]) is int and w[field]>0]
        if values:
            parts.append(name+" "+num(sum(values)))
    line=f"快手本地作品库共 {len(visible)} 条"
    if parts:
        line+="，"+"，".join(parts)
    lines.append(line+"。按各作品最近一次采集的累计值展示，仅汇总有记录的数值，不计作本期增量。")
    undated=[w for w in visible if w["state"]=="undated"]
    if undated:
        plays=[w["play_count"] for w in undated if type(w["play_count"]) is int and w["play_count"]>0]
        note="，已记录播放 "+num(sum(plays)," 次") if plays else ""
        lines.append(f"其中 {len(undated)} 条发布时间待核实"+note+"，仅列入作品库累计，不计入本期新发。")
    return lines


def _local_feedback(db,libraries,start,end,path):
    # Scan each local source once per report. The full library, not the list
    # of works published this week, determines ownership of a comment.
    owned={(key[0],item):(key,w) for key,lib in libraries.items() for item,w in lib.items()
           if w["unique"] and w["state"] in ("published","undated")}
    selected={k:{} for k in libraries}
    samples={k:set() for k in libraries}
    if not owned:
        return selected,samples
    deleted=set()
    columns=lambda table:{r[1] for r in db.execute("PRAGMA "+table)}
    raw=columns("table_info(commentrecord)")
    events=set()
    if path and Path(path).is_file():
        db.execute("ATTACH DATABASE ? AS mh",(Path(path).resolve().as_uri()+"?mode=ro",))
        events=columns("mh.table_info(interaction_event)")
        if columns("mh.table_info(comment_deleted)"):
            deleted={(p,str(a),str(i),str(c)) for p,a,i,c in db.execute(
                "SELECT platform,account_id,item_id,comment_id FROM mh.comment_deleted")}
    bounds=(start.timestamp(),end.timestamp())
    sources=[]
    if {"platform","aweme_id","watch_id","text","create_time"}<=raw:
        ident="comment_id" if "comment_id" in raw else "NULL"
        reply="reply_to" if "reply_to" in raw else "NULL"
        sources.append(f"""SELECT platform,aweme_id,{ident},create_time,text,{reply},NULL
                           FROM commentrecord WHERE watch_id=0 AND create_time>=? AND create_time<?""")
    if {"platform","account_id","note_id","comment_id","title","category","event_time","body"}<=events:
        sources.append(f"""SELECT platform,note_id,comment_id,event_time,body,NULL,account_id
                           FROM mh.interaction_event WHERE {COMMENT_EVENTS} AND account_id IS NOT NULL
                           AND event_time>=? AND event_time<?""")
    for sql in sources:
        for platform,item,comment,stamp,text,reply,owner in db.execute(sql,bounds):
            item=str(item)
            given=owned.get((platform,item))
            if not given:
                continue
            key,work=given
            if owner is not None and str(owner)!=key[1]:
                continue
            comment=str(comment or "").strip()
            if (*key,item,comment) in deleted:
                continue
            if not comment or comment=="0":
                # No stable identifier means no verified count. Keep only
                # topic hints and never retain raw customer text in a report.
                if text and owner is None:
                    samples[key].add((item,text))
                continue
            identity=item,comment
            previous=selected[key].get(identity)
            if previous:
                # A native comment's own timestamp and reply relation win.
                # A matching notice can fill a missing body without adding a row.
                if not previous[1] and text:
                    previous[1]=text
                if str(reply or "") not in ("","0"):
                    previous[2]=True
                continue
            selected[key][identity]=[stamp,text,str(reply or "") not in ("","0"),owner is not None]
    return selected,samples


def feedback(source,libraries,start,end,inbox=None):
    try:
        with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
            selected,samples=_local_feedback(db,libraries,start,end,getattr(inbox,"path",None))
    except sqlite3.OperationalError:
        return {k:"评论明细待补采。" for k in libraries}
    results={}
    for key,library in libraries.items():
        topics={}
        replies=older=notices=0
        def collect(item,text):
            for topic,pattern,action in TOPICS:
                if re.search(pattern,text or ""):
                    topics.setdefault(topic,(plain(library[item]["title"],18) or "未命名作品",action))
        for (item,_),(_,text,reply,event) in sorted(selected[key].items(),key=lambda pair:pair[1][0],reverse=True):
            work=library[item]
            replies+=reply
            older+=work["state"]=="published" and work["create_time"]<start.timestamp()
            notices+=event
            collect(item,text)
        for item,text in sorted(samples[key]):
            collect(item,text)
        if selected[key]:
            result=f"本期本地已核实 {len(selected[key])} 条评论，含楼中楼 {replies} 条，往期作品收到 {older} 条"
            if notices:
                result+=f"，其中本地互动通知补充 {notices} 条"
            result+="。"
        elif samples[key]:
            result=""
        elif key[0]=="kuaishou" and library:
            result="快手作品的评论数来自平台计数，本期暂无可核实的本地评论正文。"
        else:
            result="本期暂无可核实的本地评论明细。"
        if samples[key]:
            result+="部分历史评论缺少编号，仅用于提取主题，不计入已核实条数。"
        for topic,(title,action) in list(topics.items())[:5]:
            result+=f"《{title}》有用户关注{topic}，{action}。"
        results[key]=result
    return results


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
    window=snapshot.get("window")
    dates=""
    if isinstance(window,list) and len(window)==2 and all(
            isinstance(d,str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",d) for d in window):
        try:
            if (datetime.fromisoformat(window[1])-datetime.fromisoformat(window[0])).days==6:
                dates=f"{window[0]} 至 {window[1]}，"
        except ValueError:
            pass
    return f"账号首页近 7 天快照（{dates}北京时间 {stamp} 采集，仅供参考，不计入本期合计）  "+"，".join(values)+"。"


def generate(report,wb):
    from .report_insights import snapshot
    start,end,last,kind=period(report)
    accounts=scope(report)
    works=published(wb.source,start,end,accounts)
    libraries=_inventory(wb.source,accounts)
    store=getattr(wb,"store",None)
    _ks_supplement(store,libraries,works)
    if store and any(key[0]=="xhs" for key in libraries):
        with closing(store.connect()) as db:
            for owner,item in db.execute("""SELECT account_id,item_id FROM work_publication
                    WHERE platform='xhs' AND state='superseded'"""):
                row=libraries.get(("xhs",owner),{}).get(item)
                if row:
                    row["state"]="superseded"
    works=[w for w in works if libraries[w["key"]].get(str(w["item_id"]),{}).get("state")=="published"]
    comments=feedback(wb.source,libraries,start,end,getattr(wb,"comment_inbox",None))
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
        lines.extend(_library_notes(key,libraries[key],acc,report.get("ks_exclusions",{}).get(key[1])))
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
        if key[0] in ("douyin","kuaishou") and rows:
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
                        value=num(w.get(field),unit)
                        if field=="dou_plus" and w.get("dou_plus_cached") is True and w.get(field) is not None:
                            value+="（上次核实，本次未读取到）"
                        if field=="dou_plus" and w.get(field) is None:
                            reason={"no_label":"流量来源未显示 DOU+ 标签","unparsed":"未显示明确的投放播放次数",
                                    "conflict":"页面数值不一致","unavailable":"流量分析未能加载",
                                    "unconfirmed":"未识别到流量来源区",
                                    "no_tab":"未找到可核实的流量分析入口"}.get(w.get("dou_plus_status"))
                            if reason:
                                value+="（"+reason+"）"
                        parts.append(name+" "+value)
                for field,name,unit in (("completion_pct","完播率","%"),("average_seconds","平均播放时长"," 秒"),("bounce_pct","2 秒跳出率","%")):
                    if field in w:
                        parts.append(name+" "+num(w[field],unit))
            released=datetime.fromtimestamp(w["create_time"],ZONE)
            lines+=["#### 《"+heading+"》"+(" · 共创" if w.get("co_created") else ""),
                    f"发布时间（北京时间） {released:%Y-%m-%d %H:%M:%S}","，".join(parts)+"。"+advice(w)]
        if len(rows)>30:
            lines.append(f"本节展示最近 30 条，另有 {len(rows)-30} 条可在作品明细查看。")
        lines+=["### 评论反馈",comments[key]]
    lines.append("数据说明  未核实项不按零计算。补采只能更新当前可见数据，不能倒推历史首页数据。")
    return "\n\n".join(lines)
