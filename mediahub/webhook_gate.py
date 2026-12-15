"""Coordinate automatic notification workers without retaining webhook URLs."""
from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import sqlite3
import threading
import time

_lock=threading.Lock()
_active=set()


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS webhook_endpoint_pause(
        endpoint_hash TEXT PRIMARY KEY,due INTEGER NOT NULL)""")


def endpoint_key(target):
    # Webhook URL is an opaque, high-entropy credential. Only its digest is
    # retained locally; never expose even the digest via API or logs.
    return hashlib.sha256(target["url"].encode("utf-8")).hexdigest()


@contextmanager
def reserve(path,target):
    """Check cooldown before claiming any delivery; never wait for another send."""
    digest=endpoint_key(target)
    key=(str(Path(path).resolve()),digest)
    with _lock:
        acquired=key not in _active
        if acquired:
            _active.add(key)
    if not acquired:
        yield False
        return
    try:
        with closing(sqlite3.connect(path,timeout=2)) as db:
            due=db.execute("SELECT due FROM webhook_endpoint_pause WHERE endpoint_hash=?",(digest,)).fetchone()
        yield not due or due[0]<=int(time.time())
    finally:
        with _lock:
            _active.discard(key)


def defer(db,target,due):
    """Called in the same transaction as the delivery's retry record."""
    db.execute("DELETE FROM webhook_endpoint_pause WHERE due<=?",(int(time.time()),))
    db.execute("""INSERT INTO webhook_endpoint_pause VALUES(?,?)
        ON CONFLICT(endpoint_hash) DO UPDATE SET due=MAX(due,excluded.due)""",(endpoint_key(target),due))
