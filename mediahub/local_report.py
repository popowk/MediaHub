"""Local reporting. Only aggregate comment topics leave the local database."""
from collections import Counter
from contextlib import closing
from pathlib import Path
from datetime import datetime, timedelta, timezone
import re
import sqlite3
from . import catalog, channels_publication
from .comment_inbox import COMMENT_EVENTS
from .metrics import instant, publication_state

MODEL="本地自动报告"
STYLES=("standard","brief","review")
ZONE=timezone(timedelta(hours=8))
NAMES={"douyin":"抖音","xhs":"小红书","kuaishou":"快手","shipinhao":"视频号","tiktok":"TikTok"}
FIELDS=(("plays","播放"),("likes","点赞"),("comments","评论"),("favorites","收藏"),("shares","分享"))
TOPICS=(("询价",r"多少钱|什么价|价格|报价|怎么卖|售价","客服可按型号说明价格和安装费用"),
        ("夜视拖影",r"拖影|残影","下期用移动人物和车辆实拍展示夜间效果"),
        ("软件广告",r"广告|弹窗","请产品团队核查广告出现的位置和频率"),
        ("网络与费用",r"(?<![0-9])4[gG](?![bB])|流量费|年费","补充网络要求和长期使用费用"),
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


def _note_lifetime_reads(db,works):
    # The calendar report and its deltas retain their historical endpoints.
    # Only the published-work narrative may use a later, explicitly dated
    # cumulative reading from the same creator and note.
    now=instant(datetime.now(timezone.utc))
    for w in works:
        if w["key"][0]!="xhs":
            continue
        released=instant(datetime.fromtimestamp(w["create_time"],timezone.utc))
        row=db.execute("""SELECT value,observed_at FROM observation
              WHERE platform='xhs' AND account_id=? AND item_id=? AND metric='reads'
              AND source='xhs_creator_note_manager' AND value IS NOT NULL
              AND observed_at BETWEEN ? AND ? ORDER BY observed_at DESC LIMIT 1""",
              (w["key"][1],str(w["item_id"]),released,now)).fetchone()
        if row:
            try:
                stamp=datetime.fromisoformat(row[1]).astimezone(ZONE)
            except (ValueError,TypeError,OverflowError):
                continue
            w.update(reads=row[0],reads_at=stamp)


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


def feedback(source,libraries,start,end,inbox=None,*,brief=False):
    try:
        with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
            selected,samples=_local_feedback(db,libraries,start,end,getattr(inbox,"path",None))
    except sqlite3.OperationalError:
        return {k:([],Counter()) for k in libraries}
    results={}
    for key,library in libraries.items():
        topics={}
        replies=older=0
        def collect(item,text):
            for topic,pattern,action in TOPICS:
                if re.search(pattern,text or ""):
                    topics.setdefault(topic,(item,action))
        for (item,_),(_,text,reply,_) in sorted(selected[key].items(),key=lambda pair:pair[1][0],reverse=True):
            work=library[item]
            replies+=reply
            older+=work["state"]=="published" and work["create_time"]<start.timestamp()
            collect(item,text)
        for item,text in sorted(samples[key]):
            collect(item,text)
        received=Counter(item for item,_ in selected[key])
        paragraphs=[]
        if selected[key]:
            result=f"本期收到 {len(selected[key])} 条评论"
            if replies:
                result+=f"，其中楼中楼 {replies} 条"
            if older:
                result+=f"。往期作品收到 {older} 条"
            paragraphs.append(result+"。")
        if brief and topics:
            items=[]
            for topic in ("询价","软件广告","夜视拖影","安装条件","网络与费用","耐用性"):
                if topic in topics:
                    items.append(topic)
            results[key]=(["重点跟进"+"、".join(items[:2])+"。"+"。".join(topics[t][1] for t in items[:2])+"。"],received)
            continue
        grouped={}
        for topic,(item,action) in topics.items():
            grouped.setdefault(item,[]).append((topic,action))
        for item,pairs in grouped.items():
            title=_title(library[item])
            subject="《"+title+"》的评论" if title else "评论"
            paragraphs.append(subject+"涉及"+"、".join(t for t,_ in pairs)+"。"+"。".join(a for _,a in pairs)+"。")
        results[key]=(paragraphs,received)
    return results


def advice(w):
    # Hashtags often describe the whole channel and may not match this video.
    title=_title(w)
    bounce=w.get("bounce_pct")
    early=_known(bounce) and 40<=bounce<=100
    if re.search("夜视|夜间|晚上|补光|天光|夜晚|长夜|夜景|夜长",title):
        if early:
            return "建议用前两秒对比同一位置的夜间移动画面，再交代光照条件。"
        return "建议把移动画面和明暗对比前置，再解释参数。"
    if re.search("网线|布线|安装",title):
        return "建议沿用现场问题开场，补充距离、成本和施工过程。"
    if re.search("录像|回放",title):
        return "建议从一次异常画面切入，演示如何找到对应时段的录像。"
    if re.search("售后|质保|服务",title):
        return "建议用一次匿名的售后案例开场，展示从报修到解决问题的过程。"
    if early:
        return "建议把关键画面放在前两秒，再交代场景和条件。"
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


def _title(w):
    raw=str(w.get("title") or "").strip()
    lead=re.split(r"#|[。！!]|(?<=[？?])",raw,maxsplit=1)[0].strip()
    if len(lead)>22 and "，" in lead:
        lead=lead.split("，",1)[0]+"…"
    return plain(lead or raw,28)


def _home(home,acc):
    parts=[]
    for field,name in (("plays","首页播放"),("visits","主页访问"),("likes","点赞"),("comments","评论"),("shares","分享")):
        value=home.get(field)
        if not _known(value):
            continue
        part=name+" "+num(value," 次" if field in ("plays","visits","shares") else "")
        change=home.get("plays_change")
        if field=="plays" and type(change) is int:
            part+=("，与前 7 日持平" if change==0 else
                   "，较前 7 日"+("增加 " if change>0 else "减少 ")+num(abs(change)," 次"))
        parts.append(part)
    fans=home.get("net_followers",acc.get("delta"))
    if type(fans) is int:
        parts.append("粉丝数持平" if not fans else ("净减粉丝 " if fans<0 else "净增粉丝 ")+num(abs(fans)," 人"))
    return "，".join(parts)+"。" if parts else ""


def _known(value):
    return type(value) in (int,float) and 0<=value<float("inf")


def _metrics(w,fields):
    parts=[]
    for field,label in fields:
        value=w.get(field)
        if field=="comments" and w.get("received") and value!=w["received"]:
            if _known(value):
                parts.append("平台显示评论 "+num(value," 条"))
            parts.append("本期收到 "+num(w["received"]," 条评论"))
            continue
        if _known(value):
            stamp=w.get("reads_at") if field=="reads" else None
            prefix=f"截至 {stamp.year} 年 {stamp.month} 月 {stamp.day} 日" if stamp else ""
            parts.append(prefix+("累计" if field in ("plays","reads") else "")+label+" "+num(value," 次" if field in ("plays","reads") else ""))
    if _known(w.get("followers")) and w["followers"]:
        parts.append("涨粉 "+num(w["followers"]," 人"))
    return "，".join(parts)+"。" if parts else ""


def _quality(w):
    parts=[]
    for field,label,unit in (("average_seconds","平均播放"," 秒"),("completion_pct","完播率","%"),
                             ("bounce_pct","2 秒跳出率","%")):
        value=w.get(field)
        if _known(value) and (unit!="%" or value<=100):
            parts.append(f"{label} {value:g}{unit}")
    paid=w.get("dou_plus")
    if type(paid) is int and paid>0 and not w.get("dou_plus_cached") and w.get("dou_plus_status")!="conflict":
        parts.append("DOU+ 带来 "+num(paid," 次播放"))
    return "，".join(parts)+"。" if parts else ""


def _leader(rows,field):
    if len(rows)<2 or not all(_known(w.get(field)) for w in rows):
        return None
    first,second=sorted(rows,key=lambda w:w[field],reverse=True)[:2]
    return first if first[field]>second[field] and _title(first) else None


def _retention(rows):
    if len(rows)<2 or not all(_known(w.get("bounce_pct")) and w["bounce_pct"]<=100 for w in rows):
        return ""
    low=min(rows,key=lambda w:w["bounce_pct"])
    high=max(rows,key=lambda w:w["bounce_pct"])
    gap=round(high["bounce_pct"]-low["bounce_pct"],2)
    if not gap or not _title(low) or not _title(high) or _title(low)==_title(high):
        return ""
    return (f"《{_title(low)}》的 2 秒跳出率为 {low['bounce_pct']:g}%，"
            f"比《{_title(high)}》低 {gap:g} 个百分点。建议用同一场景分别测试这两种开场，比较前两秒的留存。")


def _sections(rows,key,acc,home,feedback_lines,style):
    # Only comparable, complete measurements support totals and rankings.
    field,label=("reads","阅读") if key[0]=="xhs" else ("plays","播放")
    fields=((field,label),)+FIELDS[1:]
    lines=[]
    if rows:
        counts=f"本期发布 {len(rows)} 条作品"
        collabs=[w for w in rows if w.get("co_created") is True]
        if collabs:
            counts+=f"，其中共创 {len(collabs)} 条"
        totals={f:sum(w[f] for w in rows) for f,_ in fields if all(_known(w.get(f)) for w in rows)}
        if field in totals:
            stamps={w["reads_at"].date() for w in rows if w.get("reads_at")}
            if field!="reads" or not stamps:
                counts+=f"，累计{label} "+num(totals[field]," 次")
            elif len(stamps)==1 and all(w.get("reads_at") for w in rows):
                stamp=next(iter(stamps))
                counts+=f"，截至 {stamp.year} 年 {stamp.month} 月 {stamp.day} 日累计阅读 "+num(totals[field]," 次")
        counts+="。"
        if collabs and len(collabs)<len(rows) and all(_known(w.get(field)) for w in collabs):
            counts+="共创作品累计"+label+" "+num(sum(w[field] for w in collabs)," 次。")
        top=_leader(rows,field)
        active=_leader(rows,"comments")
        if style=="review":
            if top:
                counts+=f"《{_title(top)}》{label}最高，达到 "+num(top[field]," 次。")
            if active:
                counts+=("该作品" if active is top else f"《{_title(active)}》")+"收到的评论最多，共 "+num(active["comments"]," 条。")
        else:
            actions="，".join(("平台评论" if f=="comments" else name)+" "+num(totals[f])
                             for f,name in fields[1:] if f in totals)
            if actions:
                counts+="这批作品累计"+actions+"。"
        lines+=["### " + ("内容复盘" if style=="review" else "汇报结论"),counts]
        if style=="review" and (contrast:=_retention(rows)):
            lines.append(contrast)
    account=_home(home,acc)
    if account and style!="review":
        lines+=["### 账号表现",account]
    if rows and style=="brief":
        highlights=[]
        if top:
            text=f"《{_title(top)}》以 "+num(top[field],f" 次{label}居首")
            if active is top:
                text+="，评论也最多，共 "+num(active["comments"]," 条")
            highlights.append(text+"。")
        if active and active is not top:
            highlights.append(f"《{_title(active)}》收到的评论最多，共 "+num(active["comments"]," 条。"))
        if highlights:
            lines+=["### 重点作品",*highlights]
    elif rows:
        lines.append("### "+("逐条复盘" if style=="review" else "作品表现"))
        suggestions=Counter(advice(w) for w in rows)
        for w in rows:
            stamp=datetime.fromtimestamp(w["create_time"],ZONE)
            title=_title(w)
            heading=("《"+title+"》" if title else f"{stamp:%m-%d %H:%M} 发布的作品")
            lines.append("#### "+heading+(" · 共创" if w.get("co_created") is True else ""))
            text=(f"{stamp.month} 月 {stamp.day} 日 {stamp:%H:%M} 发布。" if title else "")+_metrics(w,fields)+_quality(w)
            if text:
                lines.append(text)
            suggestion=advice(w)
            if suggestion and suggestions[suggestion]==1:
                lines.append(suggestion)
        shared=[message for message,n in suggestions.items() if message and n>1]
        if shared:
            lines+=["### 共性建议",*shared]
    if feedback_lines:
        lines+=["### "+("跟进建议" if style=="brief" and feedback_lines[0].startswith("重点跟进") else "评论反馈"),*feedback_lines]
    if not lines and account:
        lines+=["### 账号表现",account]
    return lines


def generate(report,wb,style="standard"):
    if style not in STYLES:
        raise ValueError("invalid report style")
    from .report_insights import snapshot
    start,end,last,kind=period(report)
    accounts=scope(report)
    works=published(wb.source,start,end,accounts)
    libraries=_inventory(wb.source,accounts)
    store=getattr(wb,"store",None)
    _ks_supplement(store,libraries,works)
    if store and any(key[0]=="xhs" for key in libraries):
        with closing(store.connect()) as db:
            _note_lifetime_reads(db,works)
            for owner,item in db.execute("""SELECT account_id,item_id FROM work_publication
                    WHERE platform='xhs' AND state='superseded'"""):
                row=libraries.get(("xhs",owner),{}).get(item)
                if row:
                    row["state"]="superseded"
    works=[w for w in works if libraries[w["key"]].get(str(w["item_id"]),{}).get("state")=="published"]
    comments=feedback(wb.source,libraries,start,end,getattr(wb,"comment_inbox",None),brief=style=="brief")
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
    for key,acc in accounts.items():
        rows=[w for w in works if w["key"]==key]
        home,details,_=snapshot(wb,key,start,last)
        readings={}
        if key[0]=="xhs":
            readings={str(v["item_id"]):v.get("metrics",{}).get("reads",{}).get("end")
                      for v in report.get("works",[]) if (v["platform"],str(v["account_id"]))==key}
        feedback_lines,received=comments[key]
        for w in rows:
            w["received"]=received[str(w["item_id"])]
            if key[0]=="xhs":
                w.setdefault("reads",readings.get(str(w["item_id"])))
            w.update(details.get(str(w["item_id"]),{}))
        sections=_sections(rows,key,acc,home if aligned else {},feedback_lines,style)
        if sections and len(accounts)>1:
            lines.append("## "+label(key))
        lines.extend(sections)
    if len(lines)==2:
        lines.append("所选周期暂无可展示的数据。")
    return "\n\n".join(lines)
