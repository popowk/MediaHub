"""Local, manually confirmed work labels and cross-platform content groups."""
from __future__ import annotations
from contextlib import closing
from pathlib import Path
import sqlite3
from . import catalog
from .metrics import PLATFORMS, publication_state

DDL="""
CREATE TABLE IF NOT EXISTS work_meta(
 platform TEXT NOT NULL, account_id TEXT NOT NULL, item_id TEXT NOT NULL,
 content_group TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(platform,account_id,item_id));
CREATE TABLE IF NOT EXISTS work_tag(
 platform TEXT NOT NULL, account_id TEXT NOT NULL, item_id TEXT NOT NULL,
 tag TEXT NOT NULL, PRIMARY KEY(platform,account_id,item_id,tag));
CREATE INDEX IF NOT EXISTS work_group_lookup ON work_meta(content_group);
CREATE INDEX IF NOT EXISTS work_tag_lookup ON work_tag(tag);
"""
COLUMNS="""w.platform,w.account_id,w.item_id,w.desc,w.media_type,w.create_time,
 w.fetched_at,w.status,w.play_count,w.like_count,w.comment_count,w.share_count,w.collect_count"""
PLATFORM_SQL="w.platform IN ('douyin','shipinhao','xhs','kuaishou','tiktok')"
# Native XHS play_count is a legacy compatibility field that may contain reads.
# Use only provenance-preserving local observations for XHS traffic. The
# primary-key prefix makes these correlated lookups indexed and account-scoped.
TRAFFIC_COLUMNS="""CASE WHEN w.platform='xhs' THEN
    (SELECT o.value FROM mh.observation o WHERE o.platform=w.platform
     AND o.account_id=CAST(w.account_id AS TEXT) AND o.item_id=w.item_id
     AND o.metric='plays' AND o.source<>'creatorhub_accountwork' ORDER BY o.observed_at DESC LIMIT 1)
    WHEN w.platform='kuaishou' THEN coalesce(
        (SELECT o.value FROM mh.observation o WHERE o.platform=w.platform
         AND o.account_id=CAST(w.account_id AS TEXT) AND o.item_id=w.item_id
         AND o.metric='plays' AND o.source='ks_creator_partial'
         AND julianday(o.observed_at)>coalesce(julianday(w.fetched_at),0)
         ORDER BY o.observed_at DESC LIMIT 1),CASE WHEN w.play_count>0 THEN w.play_count END)
    WHEN w.play_count>0 THEN w.play_count ELSE NULL END AS observed_plays,
    CASE WHEN w.platform='xhs' THEN
    (SELECT o.value FROM mh.observation o WHERE o.platform=w.platform
     AND o.account_id=CAST(w.account_id AS TEXT) AND o.item_id=w.item_id
     AND o.metric='reads' ORDER BY o.observed_at DESC LIMIT 1)
    ELSE NULL END AS observed_reads,
    CASE WHEN w.platform='xhs' THEN
    (SELECT o.value FROM mh.observation o WHERE o.platform=w.platform
     AND o.account_id=CAST(w.account_id AS TEXT) AND o.item_id=w.item_id
     AND o.metric='impressions' ORDER BY o.observed_at DESC LIMIT 1)
    ELSE NULL END AS observed_impressions"""
# SQL fragments are exclusively selected from this fixed allowlist.
WORK_ORDERS={
    "latest":"w.create_time DESC,w.id DESC",
    "oldest":"w.create_time ASC,w.id ASC",
    "plays":"observed_plays DESC,w.create_time DESC,w.id DESC",
    "reads":"observed_reads DESC,w.create_time DESC,w.id DESC",
    **{key:f"CASE WHEN w.{column}>0 THEN 0 ELSE 1 END, w.{column} DESC,w.create_time DESC,w.id DESC"
       for key,column in (("likes","like_count"),("comments","comment_count"),
                          ("shares","share_count"),("favorites","collect_count"))},
}

def identity(platform,account,item):
    if (platform not in PLATFORMS or type(account) not in (int,str)
            or not str(account).isdigit() or not 1<=len(str(account))<=30
            or not isinstance(item,str) or not 1<=len(item)<=256):
        raise ValueError("invalid work identity")
    return platform,str(account),item

def label(value,maximum=60):
    if not isinstance(value,str) or len(value.strip())>maximum or any(not c.isprintable() for c in value):
        raise ValueError("invalid work label")
    return value.strip()

class WorkLabels:
    def __init__(self,store):
        self.store=store
        with closing(store.connect()) as db,db:
            db.executescript(DDL)

    def get(self,platform,account,item):
        key=identity(platform,account,item)
        with closing(self.store.connect()) as db:
            row=db.execute("SELECT content_group FROM work_meta WHERE platform=? AND account_id=? AND item_id=?",key).fetchone()
            tags=[r[0] for r in db.execute("SELECT tag FROM work_tag WHERE platform=? AND account_id=? AND item_id=? ORDER BY tag",key)]
        return {"content_group":row[0] if row else "","tags":tags}

    def options(self):
        with closing(self.store.connect()) as db:
            return {"groups":[r[0] for r in db.execute("SELECT DISTINCT content_group FROM work_meta WHERE content_group<>'' ORDER BY content_group LIMIT 1000")],
                    "tags":[r[0] for r in db.execute("SELECT DISTINCT tag FROM work_tag ORDER BY tag LIMIT 1000")]}

    def save(self,source,payload):
        key=identity(payload.get("platform"),payload.get("account_id"),payload.get("item_id"))
        group=label(payload.get("content_group",""))
        values=payload.get("tags",[])
        if not isinstance(values,list) or len(values)>20:
            raise ValueError("invalid work label")
        tags=sorted({label(v,40) for v in values}-{""})
        if not catalog.rows(source,"SELECT 1 FROM accountwork WHERE platform=? AND CAST(account_id AS TEXT)=? AND item_id=? LIMIT 1",key):
            raise ValueError("work not found")
        with closing(self.store.connect()) as db,db:
            db.execute("INSERT INTO work_meta VALUES (?,?,?,?) ON CONFLICT(platform,account_id,item_id) DO UPDATE SET content_group=excluded.content_group",(*key,group))
            db.execute("DELETE FROM work_tag WHERE platform=? AND account_id=? AND item_id=?",key)
            db.executemany("INSERT INTO work_tag VALUES (?,?,?,?)",[(*key,t) for t in tags])
            if not tags and not group:
                db.execute("DELETE FROM work_meta WHERE platform=? AND account_id=? AND item_id=?",key)
        return self.get(*key)

    def list_works(self,source,platform="",account="",search="",offset=0,tag="",group="",sort="latest"):
        catalog.filter_platform(platform)
        if sort not in WORK_ORDERS:
            raise ValueError("invalid work sort")
        tag,group=label(tag,40),label(group)
        source=Path(source).resolve()
        if not source.is_file():
            return []
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            db.execute("ATTACH DATABASE ? AS mh",(self.store.path.resolve().as_uri()+"?mode=ro",))
            found=db.execute(f"""SELECT {COLUMNS},{TRAFFIC_COLUMNS},COALESCE(m.content_group,'') AS content_group,
                (SELECT CASE WHEN p.state='superseded' THEN p.state ELSE substr(p.state,9) END FROM mh.work_publication p WHERE p.platform=w.platform
                 AND p.account_id=CAST(w.account_id AS TEXT) AND p.item_id=w.item_id
                 AND (p.state IN ('creator_scheduled','creator_cancelled')
                     OR (p.platform='xhs' AND p.state='superseded'))) AS creator_state,
                (SELECT json_group_array(t.tag) FROM mh.work_tag t
                 WHERE t.platform=w.platform AND t.account_id=CAST(w.account_id AS TEXT) AND t.item_id=w.item_id) AS tags
                FROM accountwork w LEFT JOIN mh.work_meta m ON m.platform=w.platform
                 AND m.account_id=CAST(w.account_id AS TEXT) AND m.item_id=w.item_id
                WHERE {PLATFORM_SQL}
                  AND (?='' OR w.platform=?) AND (?='' OR CAST(w.account_id AS TEXT)=?)
                  AND (?='' OR instr(w.desc,?)>0 OR w.item_id=?)
                  AND (?='' OR m.content_group=?)
                  AND (?='' OR EXISTS(SELECT 1 FROM mh.work_tag t WHERE t.platform=w.platform
                    AND t.account_id=CAST(w.account_id AS TEXT) AND t.item_id=w.item_id AND t.tag=?))
                ORDER BY {WORK_ORDERS[sort]} LIMIT 101 OFFSET ?""",
                (platform,platform,account,account,search,search,search,group,group,tag,tag,max(0,int(offset)))).fetchall()
            import json
            from .channels_publication import overrides
            channel_states=overrides(db) if any(r["platform"]=="shipinhao" for r in found) else {}
            return [{**dict(r),"tags":sorted(json.loads(r["tags"] or "[]")),
                     "publication_state":r["creator_state"] or (
                         channel_states.get((str(r["account_id"]),r["item_id"])) if r["platform"]=="shipinhao" else None
                     ) or publication_state(r["create_time"],r["status"],r["fetched_at"])}
                    for r in found]

    def group(self,source,name,offset=0):
        name=label(name)
        if not name:
            raise ValueError("invalid work label")
        rows=self.list_works(source,group=name,offset=offset)
        return {"group":name,"rows":rows[:100],"has_more":len(rows)>100}
