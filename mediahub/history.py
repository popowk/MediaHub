"""Local AI report history, retaining the exact anonymized evidence sent to AI."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from .ai import evidence
from .report_format import markdown_sections


class History:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS reports (
              id TEXT PRIMARY KEY, created_at TEXT NOT NULL, model TEXT NOT NULL,
              start TEXT NOT NULL, end TEXT NOT NULL, platform TEXT NOT NULL,
              markdown TEXT NOT NULL, evidence TEXT NOT NULL
            )""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def save(self, report, model, markdown):
        record_id = uuid.uuid4().hex
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data = json.dumps(evidence(report), ensure_ascii=False)
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO reports VALUES (?,?,?,?,?,?,?,?)",
                       (record_id, created, model, report["start"], report["end"],
                        report["platform"], markdown, data))
        return self.get(record_id)

    def list(self, limit=100):
        limit = min(max(int(limit), 1), 200)
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT id, created_at, model, start, end, platform FROM reports "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))]

    def get(self, record_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM reports WHERE id=?", (record_id,)).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["evidence"] = json.loads(record["evidence"])
        return record

    def delete(self, record_id):
        with closing(self.connect()) as db, db:
            return db.execute("DELETE FROM reports WHERE id=?", (record_id,)).rowcount == 1


def markdown_bytes(record):
    return ("# AI 运营报告\n\n"
            + "模型：" + record["model"] + "\n\n"
            + "区间（UTC）：" + record["start"] + " — " + record["end"] + "\n\n"
            + "生成时间：" + record["created_at"] + "\n\n"
            + markdown_sections(record["evidence"]) + "\n\n## AI 分析\n\n"
            + record["markdown"] + "\n").encode("utf-8")
