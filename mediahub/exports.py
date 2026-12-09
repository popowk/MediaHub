"""Office exports and a browser-printable report (PDF via Print)."""
from __future__ import annotations

from html import escape
from io import BytesIO
import re

from .report import safe_cell, comparison_scopes

LABELS = {"plays":"播放","impressions":"曝光","reads":"阅读","likes":"点赞",
          "comments":"评论","shares":"分享","favorites":"收藏"}


def clean(value):
    if isinstance(value,str):
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]","",value)
    return value


def xlsx_bytes(report):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    summary = wb.active
    summary.title = "运营汇总"
    def append(sheet,row):
        sheet.append([safe_cell(clean(v)) for v in row])
    append(summary,["统计开始 UTC",report["start"]])
    append(summary,["统计结束 UTC",report["end"]])
    append(summary,["统计口径",report["method"]])
    append(summary,["指标","变化","有效作品","总作品"])
    for key,value in report["totals"].items():
        append(summary,[LABELS.get(key,key),value["delta"],value["covered"],value["total"]])
    accounts = wb.create_sheet("账号汇总")
    append(accounts,["平台","账号 ID","作品数","指标","变化","有效作品","总作品"])
    for a in report["accounts"]:
        for key,value in a["metrics"].items():
            append(accounts,[a["platform"],a["account_id"],a["work_count"],LABELS.get(key,key),
                             value["delta"],value["covered"],value["total"]])
    works = wb.create_sheet("作品明细")
    append(works,["平台","账号 ID","作品 ID","指标","期初","期末","变化","状态","期初观测 UTC","期末观测 UTC"])
    for row in report["works"]:
        for key,value in row["metrics"].items():
            append(works,[row["platform"],row["account_id"],row["item_id"],LABELS.get(key,key),
                          value["start"],value["end"],value["delta"],value["status"],
                          value["start_at"],value["end_at"]])
    sheets=[(summary,4),(accounts,1),(works,1)]
    if report.get("account_groups"):
        groups=wb.create_sheet("分组汇总")
        append(groups,["当前账号分组","账号数","作品数","指标","变化","有效作品","总作品"])
        for g in report["account_groups"]:
            for key,m in g["metrics"].items():
                append(groups,["未知分组" if g["group"] is None else g["group"] or "未分组",g["account_count"],g["work_count"],LABELS.get(key,key),m["delta"],m["covered"],m["total"]])
        sheets.append((groups,1))
    if report.get("comparison"):
        comp=report["comparison"]
        ws=wb.create_sheet("周期对比")
        append(ws,["基期开始 UTC",comp["start"]])
        append(ws,["基期结束 UTC",comp["end"]])
        append(ws,["统计口径",comp["method"]])
        append(ws,["范围","指标","本期","基期","差额","增长率(%)","匹配作品","共同作品"])
        for label,metrics in comparison_scopes(comp):
            for key,m in metrics.items():
                append(ws,[label,LABELS.get(key,key),m["current"],m["previous"],m["difference"],m["percent"],m["matched"],m["common_works"]])
        sheets.append((ws,4))
    for ws,header in sheets:
        for cell in ws[header]:
            cell.font = Font(color="FFFFFF",bold=True)
            cell.fill = PatternFill("solid",fgColor="24476A")
        ws.freeze_panes = "A"+str(header+1)
        if ws is not summary:
            ws.auto_filter.ref = f"A{header}:{get_column_letter(ws.max_column)}{ws.max_row}"
        for col in ws.columns:
            length = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[get_column_letter(col[0].column)].width = min(70,max(14,length+4))
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def docx_bytes(record):
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    doc.add_heading("AI 运营报告",0)
    for k,v in (("模型",record["model"]),("区间（UTC）",record["start"]+" — "+record["end"]),
                ("生成时间",record["created_at"])):
        doc.add_paragraph(k+"："+clean(v))
    doc.add_heading("统计依据",1)
    doc.add_paragraph(clean(record["evidence"]["method"]))
    table = doc.add_table(rows=1,cols=4)
    table.style = "Table Grid"
    for c,v in zip(table.rows[0].cells,["指标","变化","有效作品","总作品"]):
        c.text = v
    for key,value in record["evidence"]["totals"].items():
        for c,v in zip(table.add_row().cells,[LABELS.get(key,key),value["delta"],value["covered"],value["total"]]):
            c.text = "未知" if v is None else str(v)
    comp=record["evidence"].get("comparison")
    if comp:
        doc.add_heading("周期对比",1)
        doc.add_paragraph(comp["start"]+" — "+comp["end"])
        doc.add_paragraph(comp["method"])
        table=doc.add_table(rows=1,cols=6)
        table.style="Table Grid"
        for c,v in zip(table.rows[0].cells,["指标","本期","基期","差额","增长率(%)","匹配作品"]):
            c.text=v
        for k,m in comp["totals"].items():
            for c,v in zip(table.add_row().cells,[LABELS.get(k,k),m["current"],m["previous"],m["difference"],m["percent"],m["matched"]]):
                c.text="未知" if v is None else str(v)
    doc.add_heading("AI 分析",1)
    for line in clean(record["markdown"]).splitlines():
        if line.startswith("#"):
            doc.add_heading(line.lstrip("#").strip(),2)
        else:
            doc.add_paragraph(line)
    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def printable_html(record):
    def esc(value):
        return escape(str(value if value is not None else "未知"))
    rows = "".join("<tr>"+"".join("<td>"+esc(v)+"</td>" for v in
                   [LABELS.get(k,k),m["delta"],m["covered"],m["total"]])+"</tr>"
                   for k,m in record["evidence"]["totals"].items())
    comparison=""
    comp=record["evidence"].get("comparison")
    if comp:
        pairs="".join("<tr>"+"".join("<td>"+esc(v)+"</td>" for v in
                       [LABELS.get(k,k),m["current"],m["previous"],m["difference"],m["percent"],m["matched"]])+"</tr>"
                      for k,m in comp["totals"].items())
        comparison=("<h2>周期对比</h2><p>"+esc(comp["start"])+" — "+esc(comp["end"])+"</p><p>"+esc(comp["method"])+"</p>"
                    "<table><thead><tr><th>指标</th><th>本期</th><th>基期</th><th>差额</th><th>增长率(%)</th><th>匹配作品</th></tr></thead><tbody>"+pairs+"</tbody></table>")
    return ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>MediaHub AI 运营报告</title>"
            "<style>body{font:15px system-ui,sans-serif;max-width:850px;margin:30px auto;padding:20px;color:#17243a}"
            "table{border-collapse:collapse;width:100%}td,th{border:1px solid #ddd;padding:8px;text-align:left}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.8}"
            "@media print{button{display:none}body{margin:0;max-width:none}}</style>"
            "<button onclick='window.print()'>打印 / 保存 PDF</button><h1>AI 运营报告</h1>"
            "<p>模型："+esc(record["model"])+"</p><p>区间（UTC）："+esc(record["start"])+" — "+esc(record["end"])+"</p>"
            "<h2>统计依据</h2><p>"+esc(record["evidence"]["method"])+"</p>"
            "<table><thead><tr><th>指标</th><th>变化</th><th>有效作品</th><th>总作品</th></tr></thead><tbody>"
            +rows+"</tbody></table>"+comparison+"<h2>AI 分析</h2><pre>"+esc(record["markdown"])+"</pre></html>").encode("utf-8")
