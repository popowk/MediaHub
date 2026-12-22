"""Read own-account work observations from a local CreatorHub database.

This adapter does not copy upstream code, credentials or raw platform payloads.
It never modifies the upstream database.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .metrics import PLATFORMS, Store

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
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            f"SELECT platform, account_id, item_id, fetched_at, {fields} FROM accountwork "
            "WHERE fetched_at IS NOT NULL"
        )
        for row in rows:
            if row["platform"] not in PLATFORMS or not row["item_id"] or row["account_id"] is None:
                skipped += 1
                continue
            identity=(row["platform"],str(row["account_id"]),row["item_id"],row["fetched_at"])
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
