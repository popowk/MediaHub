"""Read own-account work observations from a local CreatorHub database.

This adapter does not copy upstream code, credentials or raw platform payloads.
It never modifies the upstream database.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit
from pathlib import Path
import sqlite3

from .metrics import PLATFORMS, Store, instant, publication_state

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / ".upstream" / "creatorhub" / "data" / "creatorhub.db"
DEFAULT_STORE = ROOT / "data" / "metrics.sqlite"
FIELD_MAP = {
    "play_count": "plays",
    "like_count": "likes",
    "comment_count": "comments",
    "share_count": "shares",
    "collect_count": "favorites",
}


def observed_time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    # Upstream stores naive UTC datetimes.
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def _generation(path):
    def signature(p):
        try:
            st=p.stat()
            return st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns
        except FileNotFoundError:
            return None
    return path,signature(path),signature(Path(str(path)+"-wal"))


def _xhs_aliases(db,store,columns):
    """Suppress a second public ID only with a unique creator-confirmed counterpart."""
    if not {"desc","cover_url","create_time","media_type","status"}<=columns:
        return set()
    pairs={}
    for account,item,title,cover,stamp,kind,status in db.execute("""
            SELECT account_id,item_id,desc,cover_url,create_time,media_type,status
            FROM accountwork WHERE platform='xhs' AND create_time>0"""):
        if not (isinstance(title,str) and title.strip() and isinstance(cover,str)
                and isinstance(item,str) and re.fullmatch("[0-9a-f]{24}",item)):
            continue
        try:
            url=urlsplit(cover)
            if not (url.hostname or "").endswith(".xhscdn.com"):
                continue
        except ValueError:
            continue
        asset=url.path.rsplit("/",1)[-1].split("!",1)[0]
        if not re.fullmatch("[a-zA-Z0-9_-]{20,128}",asset):
            continue
        key=(str(account),stamp,title,kind,asset)
        pairs.setdefault(key,[]).append((item,status))
    aliases=set()
    with closing(store.connect()) as local:
        def verified(item):
            return local.execute("""SELECT 1 FROM observation WHERE platform='xhs'
                AND account_id=? AND item_id=? AND metric='reads'
                AND source='xhs_creator_note_manager' AND value IS NOT NULL LIMIT 1""",
                (owner,item)).fetchone() is not None
        for (owner,*_),rows in pairs.items():
            if len(rows)!=2 or any(status for _,status in rows):
                continue
            a,b=sorted(item for item,_ in rows)
            if (a[8:16]=="00000000" and b[8:16]=="00000002"
                    and a[:8]==b[:8] and a[16:20]==b[16:20]
                    and verified(a) and not verified(b)):
                aliases.add((owner,b))
    return aliases


def sync(source: Path, destination: Path, *, cache=None) -> dict:
    source, destination = source.resolve(), destination.resolve()
    if source == destination:
        raise ValueError("source and destination must differ")
    if not source.is_file():
        raise FileNotFoundError("upstream database not found; sync own account works first")
    fields = ", ".join(FIELD_MAP)
    store = Store(destination)
    # The caller serializes refreshes. Only reuse rows from a completely
    # successful pass against the same unchanged destination generation.
    previous={}
    if cache is not None and cache.get("generation")==_generation(destination):
        previous=cache.get("rows",{})
    current={}
    processed = skipped = reused = 0
    pending = []
    publications=[]
    now=datetime.now(timezone.utc).timestamp()
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        columns={c[1] for c in db.execute("PRAGMA table_info(accountwork)")}
        extra=", ".join(name if name in columns else "NULL AS "+name for name in ("create_time","status"))
        from .channels_publication import overrides
        channel_states=overrides(db)
        aliases=_xhs_aliases(db,store,columns)
        rows = db.execute(
            f"SELECT platform, account_id, item_id, fetched_at, {extra}, {fields} FROM accountwork"
        )
        for row in rows:
            if row["platform"] not in PLATFORMS or not row["item_id"] or row["account_id"] is None:
                skipped += 1
                continue
            identity=(row["platform"],str(row["account_id"]),row["item_id"],row["fetched_at"])
            state=publication_state(row["create_time"],row["status"],row["fetched_at"],now=now)
            if row["platform"]=="shipinhao":
                state=channel_states.get(identity[1:3],state)
            if row["platform"]=="xhs" and identity[1:3] in aliases and state=="published":
                state="superseded"
            published=instant(datetime.fromtimestamp(row["create_time"],timezone.utc)) if state=="published" else ""
            if "create_time" in columns or "status" in columns:
                publications.append((*identity[:3],state,published))
            if state not in ("published","undated") or not row["fetched_at"]:
                skipped+=1
                continue
            if cache is not None:
                signature=tuple((type(row[field]),row[field]) for field in FIELD_MAP)
                if previous.get(identity)==signature:
                    current[identity]=signature
                    processed+=1
                    reused+=1
                    continue
            try:
                when = observed_time(row["fetched_at"])
            except (TypeError, ValueError):
                skipped += 1
                continue
            # Upstream integer fields default to zero, so zero cannot establish
            # a genuine observed zero without extra platform-specific evidence.
            values = {
                metric: row[field] if type(row[field]) is int and row[field] > 0 else None
                for field, metric in FIELD_MAP.items()
            }
            # Legacy XHS play_count may contain reads or exposure and cannot establish provenance.
            # Native creator-center observations record both independently.
            if row["platform"] == "xhs":
                values.pop("plays", None)
            if cache is not None:
                current[identity]=signature
            pending.append((row["platform"], str(row["account_id"]), row["item_id"],
                            when, values, "creatorhub_accountwork"))
            if len(pending)>=200:
                store.observe_batch(pending)
                processed+=len(pending)
                pending.clear()
        if pending:
            store.observe_batch(pending)
            processed+=len(pending)
    if publications:
        with closing(store.connect()) as local,local:
            local.executemany("""INSERT INTO work_publication VALUES(?,?,?,?,?)
                ON CONFLICT(platform,account_id,item_id) DO UPDATE SET
                state=excluded.state,published_at=excluded.published_at
                WHERE state NOT IN ('creator_scheduled','creator_cancelled')
                  AND (state<>excluded.state OR published_at<>excluded.published_at)""",publications)
    result={"processed": processed, "skipped": skipped, "zero_policy": "unknown"}
    if cache is not None:
        cache.update(generation=_generation(destination),rows=current)
        result["reused"]=reused
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Import local own-account work observations")
    parser.add_argument("--source", type=Path, default=DEFAULT_DB)
    parser.add_argument("--destination", type=Path, default=DEFAULT_STORE)
    args = parser.parse_args()
    print(json.dumps(sync(args.source, args.destination)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
