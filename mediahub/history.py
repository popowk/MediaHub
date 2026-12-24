"""Local AI report history, retaining the exact anonymized evidence sent to AI."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime, timezone
import json
import re
from pathlib import Path
import sqlite3
import uuid

from .ai import compact_evidence, manual_prompt, has_report_metrics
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
            db.execute("""CREATE TABLE IF NOT EXISTS manual_reports (
              id TEXT PRIMARY KEY, created_at TEXT NOT NULL, start TEXT NOT NULL,
              end TEXT NOT NULL, platform TEXT NOT NULL, evidence TEXT NOT NULL,
              imported INTEGER NOT NULL DEFAULT 0
            )""")

            # Ascending indexes can be scanned backwards, including SQLite's
            # implicit rowid tie-breaker, matching the existing DESC ordering.
            db.execute("CREATE INDEX IF NOT EXISTS reports_created ON reports(created_at)")
            db.execute("""CREATE INDEX IF NOT EXISTS manual_reports_unimported_created
                          ON manual_reports(created_at) WHERE imported=0""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def save(self, report, model, markdown):
        record_id = uuid.uuid4().hex
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data = compact_evidence(report)
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO reports VALUES (?,?,?,?,?,?,?,?)",
                       (record_id, created, model, report["start"], report["end"],
                        report["platform"], markdown, data))
        return self.get(record_id)

    def prepare_manual(self, report, config):
        if not has_report_metrics(report):
            raise ValueError("暂无有效作品或粉丝指标，请先同步账号数据")
        ident=uuid.uuid4().hex
        data=json.loads(compact_evidence(report))
        prompt=manual_prompt(ident,data,config)
        created=datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self.connect()) as db,db:
            db.execute("INSERT INTO manual_reports VALUES (?,?,?,?,?,?,0)",
                       (ident,created,report["start"],report["end"],report["platform"],
                        json.dumps(data,ensure_ascii=False)))
            # Bound abandoned exports, not actual report history.
            db.execute("""DELETE FROM manual_reports WHERE imported=0 AND id NOT IN
                       (SELECT id FROM manual_reports WHERE imported=0
                        ORDER BY created_at DESC,rowid DESC LIMIT 100)""")
        return {"request_id":ident,"prompt":prompt,"start":report["start"],"end":report["end"]}

    @staticmethod
    def parse_manual(raw):
        if not isinstance(raw,str) or not raw.strip() or len(raw)>200000:
            raise ValueError("请粘贴完整 AI 回传 JSON（最多20万字符）")
        raw=raw.strip()
        fenced=re.fullmatch(r"```(?:json)?[ \t]*\r?\n([\s\S]+?)\r?\n```",raw,re.I)
        if fenced:
            raw=fenced.group(1)
        try:
            def unique_fields(pairs):
                result={}
                for key,value in pairs:
                    if key in result:
                        raise ValueError("重复字段")
                    result[key]=value
                return result
            obj=json.loads(raw,object_pairs_hook=unique_fields)
        except (ValueError,RecursionError):
            raise ValueError("回传格式无效，请让 AI 按指定 JSON 格式重新输出") from None
        if not isinstance(obj,dict) or set(obj)!={"schema","request_id","markdown"} or obj.get("schema")!="mediahub.report.v1":
            raise ValueError("回传格式无效：需要 schema、request_id 和 markdown")
        ident=obj["request_id"]
        markdown=obj["markdown"]
        if not isinstance(ident,str) or not re.fullmatch(r"[a-f0-9]{32}",ident):
            raise ValueError("回传任务编号无效")
        if not isinstance(markdown,str) or not markdown.strip() or len(markdown)>100000 or markdown.strip()=="在此填写完整中文 Markdown 运营报告":
            raise ValueError("报告正文为空、未填写或过长")
        markdown=markdown.strip()
        try:
            markdown.encode("utf-8")
        except UnicodeError:
            raise ValueError("报告正文含无效字符") from None
        return ident,markdown

    def preview_manual(self, raw):
        ident,markdown=self.parse_manual(raw)
        with closing(self.connect()) as db:
            snapshot=db.execute("SELECT * FROM manual_reports WHERE id=?",(ident,)).fetchone()
            if snapshot is None:
                raise ValueError("找不到原始分析任务，请重新复制分析参数")
            if snapshot["imported"]:
                existing=db.execute("SELECT markdown FROM reports WHERE id=?",(ident,)).fetchone()
                if existing is None:
                    raise ValueError("该报告已删除，请重新复制分析参数")
                if existing["markdown"]!=markdown:
                    raise ValueError("该任务已有报告，请重新复制参数生成新的报告")
            return {"request_id":ident,"start":snapshot["start"],"end":snapshot["end"],
                    "platform":snapshot["platform"],"markdown":markdown,
                    "imported":bool(snapshot["imported"])}

    def import_manual(self, raw):
        ident,markdown=self.parse_manual(raw)
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            snapshot=db.execute("SELECT * FROM manual_reports WHERE id=?",(ident,)).fetchone()
            if snapshot is None:
                raise ValueError("找不到原始分析任务，请重新复制分析参数")
            existing=db.execute("SELECT markdown FROM reports WHERE id=?",(ident,)).fetchone()
            if snapshot["imported"]:
                if existing is None:
                    raise ValueError("该报告已删除，请重新复制分析参数")
                if existing["markdown"]!=markdown:
                    raise ValueError("该任务已有报告，请重新复制参数生成新的报告")
            else:
                created=datetime.now(timezone.utc).isoformat(timespec="seconds")
                db.execute("INSERT INTO reports VALUES (?,?,?,?,?,?,?,?)",
                           (ident,created,"手动导入 AI",snapshot["start"],snapshot["end"],
                            snapshot["platform"],markdown,snapshot["evidence"]))
                db.execute("UPDATE manual_reports SET imported=1,evidence='' WHERE id=?",(ident,))
        return self.get(ident)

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
    if record["model"]=="本地自动报告":
        return (record["markdown"].rstrip()+"\n").encode("utf-8")
    return ("# AI 运营报告\n\n"
            + "模型：" + record["model"] + "\n\n"
            + "区间（UTC）：" + record["start"] + " — " + record["end"] + "\n\n"
            + "生成时间：" + record["created_at"] + "\n\n"
            + markdown_sections(record["evidence"]) + "\n\n## AI 分析\n\n"
            + record["markdown"] + "\n").encode("utf-8")
