"""Read-only, opt-in local snapshots of Douyin's visible interaction panel.

These labels need not contain a platform ID or precise timestamp. Never turn
them into pending events, synthesize dates, send Webhooks or mark anything read.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

SCRIPT = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
STATES = {"rows", "empty", "unverified", "closed", "unavailable", "incomplete"}
ACTIONS = {"评论了你的作品":"mentions","回复了你的评论":"mentions","赞了你的评论":"likes","收藏了你的作品":"likes","赞了你的作品": "likes", "关注了你": "connections", "在发布作品时提到了你": "mentions"}
MAX_AGE = 86400
AUTO_PAGES=set()  # IDs of disposable tabs with a separate read-only handler


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS interaction_douyin_panel(
        account_id INTEGER PRIMARY KEY, state TEXT NOT NULL, observed INTEGER NOT NULL,
        snapshot_at INTEGER NOT NULL DEFAULT 0, items TEXT NOT NULL DEFAULT '[]')""")


def page_ok(url):
    try:
        u = urlsplit(url)
        return u.scheme == "https" and u.netloc == "www.douyin.com"
    except (TypeError, ValueError):
        return False


def sanitize(rows):
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:30]:
        if not isinstance(row, dict):
            continue
        a = row.get("action")
        if not isinstance(a, str) or a not in ACTIONS or row.get("category") != ACTIONS[a]:
            continue
        item = {"action": a, "category": ACTIONS[a]}
        for name, limit in (("actor", 80), ("body", 360), ("time_label", 32)):
            s = row.get(name)
            if not isinstance(s, str) or len(s)>limit or any(ord(c)<32 for c in s):
                break
            item[name] = s.strip()
        else:
            if item["actor"] and item["time_label"]:
                out.append(item)
    return out


def store(path, account, state, rows, *, require_auto=False):
    if type(account) is not int or account<=0 or state not in STATES:
        return
    rows = sanitize(rows) if state == "rows" else []
    if state == "rows" and not rows:
        state = "unverified"
    now = int(time.time())
    confirmed = state in ("rows", "empty")
    content = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.4)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()!=(1,):
            return
        if require_auto and db.execute("SELECT douyin_auto FROM interaction_config WHERE id=1").fetchone()!=(1,):
            return
        old=db.execute("SELECT state,observed,items FROM interaction_douyin_panel WHERE account_id=?",(account,)).fetchone()
        if old and old[0]==state and now-old[1]<70 and (not confirmed or old[2]==content):
            return
        db.execute("""INSERT INTO interaction_douyin_panel VALUES(?,?,?,?,?)
            ON CONFLICT(account_id) DO UPDATE SET state=excluded.state,observed=excluded.observed,
              snapshot_at=CASE WHEN ?>0 THEN excluded.snapshot_at ELSE snapshot_at END,
              items=CASE WHEN ?>0 THEN excluded.items ELSE items END""",
            (account,state,now,now if confirmed else 0,content,confirmed,confirmed))


def previews(db, accounts, category, enabled):
    if not enabled:
        return []
    # Only current, active and explicitly selected accounts supplied by caller.
    out=[]
    now=int(time.time())
    for account,name in accounts.items():
        rec=db.execute("SELECT state,observed,snapshot_at,items FROM interaction_douyin_panel WHERE account_id=? AND observed>=?",
                       (account,now-MAX_AGE)).fetchone()
        if not rec:
            continue
        state,observed,stamp,content=rec
        try:
            rows=sanitize(json.loads(content)) if now-MAX_AGE<=stamp<=now+5 and len(content)<=100000 else []
        except (TypeError,ValueError,RecursionError):
            rows=[]
        out.append({"account_id":account,"account_name":name,"state":state if state in STATES else "unverified",
                    "observed":observed,"snapshot_at":stamp if now-MAX_AGE<=stamp<=now+5 else 0,
                    "rows":[row for row in rows if not category or row["category"]==category]})
    return out



# A DOM-only wakeup for a short-lived, manually opened panel that is hydrated
# from cache and therefore emits no notifications request. A boolean hint only:
# the existing first-party visible-panel parser must verify every row afresh.
# No bindings, page globals, navigation, clicks or network traffic.
RENDER_WAKE = r"""() => {
 let done, watcher, timer, stopped=false;
 const promise=new Promise(resolve=>done=resolve);
 function finish(v=false){
  if(stopped)return;stopped=true;
  if(watcher)watcher.disconnect();clearTimeout(timer);
  removeEventListener("pagehide",close);done(v===true);
 }
 const close=()=>finish(false);
 if(location.origin!=="https://www.douyin.com"||top!==self||!document.body){
  finish();return {promise,close};
 }
 let deliveries=0;
 const cue=s=>/^(?:互动消息|全部消息|评论了你的作品|回复了你的评论|赞了你的评论|收藏了你的作品|赞了你的作品|关注了你|在发布作品时提到了你)(?:\s*(?:刚刚|昨天|前天|今天|\d{1,2}:\d{2}))?$/u.test(s.trim());
 watcher=new MutationObserver(records=>{
  // One bounded check of the changed subtree, not repeated scans of the feed.
  if(++deliveries>96){finish(false);return;}
  let left=300;
  const check=t=>{
   if(t.nodeType!==Node.TEXT_NODE||t.length>32||!cue(t.data))return false;
   const n=t.parentElement;
   return n && !n.closest('script,style,template,[hidden],[inert],[aria-hidden="true"]')
         && !!n.getClientRects().length;
  };
  const inspect=n=>{
   if(--left<0)return false;
   if(n.nodeType===Node.TEXT_NODE)return check(n);
   if(n.nodeType!==Node.ELEMENT_NODE||n.matches('body,html,main,#root,#app,script,style,template'))return false;
   const walk=document.createTreeWalker(n,NodeFilter.SHOW_TEXT);
   let t;while(left-->0&&(t=walk.nextNode()))if(check(t))return true;
   return false;
  };
  for(const r of records.slice(0,40)){
   if(left<=0)break;
   if(r.type==="childList"){
    for(let k=0;k<Math.min(r.addedNodes.length,20)&&left>0;k++)if(inspect(r.addedNodes[k])){finish(true);return;}
   } else if(inspect(r.target)){finish(true);return;}
  }
 });
 watcher.observe(document.body,{subtree:true,childList:true,characterData:true,attributes:true,
      attributeFilter:["hidden","aria-hidden","style","open","class"]});
 addEventListener("pagehide",close,{once:true});timer=setTimeout(close,11500);
 return {promise,close};
}"""


async def _render_wake(page):
    handle=None
    try:
        if page.is_closed() or not page_ok(page.url) or not callable(getattr(page,"evaluate_handle",None)):
            return None
        handle=await asyncio.wait_for(page.evaluate_handle(RENDER_WAKE),1.5)
        if await asyncio.wait_for(handle.evaluate("h=>h.promise"),12) is True and page_ok(page.url):
            return page
    except Exception:
        pass  # detached frame/closed page: ordinary periodic sampling remains
    finally:
        if handle is not None:
            try:
                await asyncio.wait_for(handle.evaluate("h=>h.close()"),.4)
            except Exception:
                pass
            try:
                await asyncio.wait_for(handle.dispose(),.4)
            except Exception:
                pass
    return None


async def _wait_signal(wake,pages):
    # A closed/unsupported tab must not create a tight loop; wait for the
    # other eligible tabs or the original poll deadline. Cancel and clean all.
    pending={asyncio.create_task(_render_wake(page)) for page in pages}
    http=asyncio.create_task(wake.wait())
    pending.add(http)
    due=asyncio.get_running_loop().time()+12
    try:
        while pending:
            left=due-asyncio.get_running_loop().time()
            if left<=0:break
            done,pending=await asyncio.wait(pending,timeout=left,return_when=asyncio.FIRST_COMPLETED)
            if not done:break
            for task in done:
                if task is not http and (page:=task.result()) is not None:return page
            if http in done:
                await asyncio.sleep(.6)
                break
    finally:
        for task in pending:task.cancel()
        await asyncio.gather(*pending,return_exceptions=True)
    return None

class _NewTabWake:
    """A new native page may render cached notices before the old 12 s poll."""
    def __init__(self,context,wake,active):
        self.context=context
        self.wake=wake
        self.active=active
        self.priority=None
        self.pending={}
        if callable(getattr(context,"on",None)):
            context.on("page",self.attach)
            for page in list(context.pages)[-12:]:
                self.attach(page,existing=True)

    def attach(self,page,*,existing=False):
        if not self.active() or page.is_closed():
            return
        if page_ok(page.url):
            if not existing:
                self.priority=page
                self.wake.set()
            return
        # A newly created foreground tab often starts blank. Observe only
        # readiness, not requests/content; discard after the first real load.
        key=id(page)
        if page.url!="about:blank" or key in self.pending or not callable(getattr(page,"on",None)):
            return
        if len(self.pending)>=12:
            self.remove(next(iter(self.pending)))
        def loaded(*_):
            if page.url=="about:blank" and not page.is_closed():
                return
            self.remove(key)
            if self.active() and not page.is_closed() and page_ok(page.url):
                self.priority=page
                self.wake.set()
        def closed(*_):
            self.remove(key)
        self.pending[key]=(page,loaded,closed)
        page.on("domcontentloaded",loaded)
        page.on("close",closed)

    def remove(self,key):
        if (entry:=self.pending.pop(key,None)) is not None:
            page,loaded,closed=entry
            for event,handler in (("domcontentloaded",loaded),("close",closed)):
                try:page.remove_listener(event,handler)
                except Exception:pass

    def close(self):
        try:self.context.remove_listener("page",self.attach)
        except Exception:pass
        for key in list(self.pending):
            self.remove(key)
        self.priority=None

def new_tab_wake(context,path,active,wake):
    from .interaction_probe import capture_enabled
    return _NewTabWake(context,wake,lambda:active() and capture_enabled(path))


async def observe(context,path,account,active,wake,ready=None):
    from .interaction_probe import capture_enabled
    cursor=0
    priority=None
    last_dom_wake=False
    while active():
        wake.clear()
        watched=[]
        try:
            if capture_enabled(path):
                pages=[p for p in reversed(list(context.pages)) if id(p) not in AUTO_PAGES and not p.is_closed() and page_ok(p.url)]
                if pages:
                    # Bounded across busy accounts without starving later tabs.
                    batch=[pages[(cursor+i)%len(pages)] for i in range(min(4,len(pages)))]
                    cursor=(cursor+len(batch))%len(pages)
                    if ready is not None and ready.priority is not None:
                        priority,ready.priority=ready.priority,None
                    if priority in pages:
                        batch=[priority,*[p for p in batch if p is not priority]][:4]
                    priority=None
                    best=("closed",[])
                    closed=0
                    rank={"closed":0,"unavailable":1,"incomplete":2,"unverified":3,"empty":4,"rows":5}
                    for page in batch:
                        start=page.url
                        try:
                            seen=await asyncio.wait_for(page.evaluate(SCRIPT),2)
                        except Exception:
                            seen={"state":"unavailable"}
                        if not active():return
                        if page.is_closed() or page.url!=start or not page_ok(page.url) or not isinstance(seen,dict):
                            continue
                        state=seen.get("state")
                        if state=="closed":closed+=1
                        if state in ("closed","unverified","empty","rows"):
                            watched.append(page)
                        if isinstance(state,str) and state in rank and rank[state]>rank[best[0]]:
                            best=(state,seen.get("rows",[]))
                    if active() and (best[0]!="closed" or closed==len(pages)):
                        store(path,account,*best)
        except (OSError,ValueError,RuntimeError,sqlite3.Error,AttributeError):
            pass
        if watched and active() and last_dom_wake:
            # Bound re-sampling under frequent DOM mutations. This delay
            # follows the sample, so a newly opened short-lived panel is seen.
            await asyncio.sleep(.5)
        priority=await _wait_signal(wake,watched)
        last_dom_wake=priority is not None
