"""Office exports and a browser-printable report (PDF via Print)."""
from __future__ import annotations

from html import escape
from io import BytesIO
import re

from .report import safe_cell, comparison_scopes
from .report_format import sections, notes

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
    append(works,["平台","账号 ID","作品 ID","指标","期初","期末","变化","状态","期初观测 UTC","期末观测 UTC","发布时间 UTC"])
    for row in report["works"]:
        for key,value in row["metrics"].items():
            append(works,[row["platform"],row["account_id"],row["item_id"],LABELS.get(key,key),
                          value["start"],value["end"],value["delta"],value["status"],
                          value["start_at"],value["end_at"],row.get("published_at")])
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
    if report.get("followers"):
        f=report["followers"]
        ws=wb.create_sheet("粉丝统计")
        append(ws,["期初快照日期（北京）",f["start_date"]])
        append(ws,["期末快照日期（北京）",f["end_date"]])
        append(ws,["统计口径",f["method"]])
        append(ws,["平台","账号ID","账号","最新快照日期","最新粉丝","期初粉丝","期末粉丝","净增粉"])
        for row in f["accounts"]:
            append(ws,[row[k] for k in ("platform","account_id","account_name","latest_date","latest","start","end","delta")])
        append(ws,["合计",None,None,None,None,None,f["end"],f["delta"]])
        append(ws,["覆盖账号",None,None,None,None,f["total_accounts"],f["end_covered"],f["covered"]])
        sheets.append((ws,4))
        trend=wb.create_sheet("粉丝趋势")
        append(trend,["日期","已覆盖账号粉丝合计","覆盖账号","总账号"])
        for row in f["trend"]:
            append(trend,[row["date"],row["value"],row["covered"],f["total_accounts"]])
        sheets.append((trend,1))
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
    from docx.shared import Pt, Inches, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    doc=Document()
    section=doc.sections[0]
    section.top_margin=section.bottom_margin=Inches(.7)
    section.left_margin=section.right_margin=Inches(.7)
    normal=doc.styles["Normal"]
    normal.font.name="Arial"
    normal.font.size=Pt(10)
    normal.paragraph_format.space_after=Pt(6)
    for name in ("Heading 1","Heading 2"):
        doc.styles[name].font.color.rgb=RGBColor.from_string("24476A")
    if record["model"]=="本地自动报告":
        for level,line in report_lines(record):
            if level:
                doc.add_heading(clean(line),level-1)
            else:
                doc.add_paragraph(clean(line))
        out=BytesIO()
        doc.save(out)
        return out.getvalue()
    doc.add_heading("AI 运营报告",0)
    for k,v in (("模型",record["model"]),("区间（UTC）",record["start"]+" — "+record["end"]),
                ("生成时间",record["created_at"])):
        doc.add_paragraph(k+"："+clean(v))
    doc.add_heading("统计依据",1)
    for line in notes(record["evidence"]):
        doc.add_paragraph(clean(line))
    for title,headers,rows in sections(record["evidence"]):
        doc.add_heading(title,1)
        table=doc.add_table(rows=1,cols=len(headers))
        table.style="Table Grid"
        repeat=OxmlElement("w:tblHeader")
        table.rows[0]._tr.get_or_add_trPr().append(repeat)
        for c,v in zip(table.rows[0].cells,headers):
            c.text=v
            shade=OxmlElement("w:shd")
            shade.set(qn("w:fill"),"24476A")
            c._tc.get_or_add_tcPr().append(shade)
            for run in c.paragraphs[0].runs:
                run.bold=True
                run.font.color.rgb=RGBColor.from_string("FFFFFF")
        for row in rows:
            for c,v in zip(table.add_row().cells,row):
                c.text=clean(str(v))
    doc.add_heading("AI 分析",1)
    for line in clean(record["markdown"]).splitlines():
        if re.match(r"^#{1,6}\s",line):
            doc.add_heading(line.lstrip("#").strip(),2)
        elif line.strip():
            doc.add_paragraph(line)
    out=BytesIO()
    doc.save(out)
    return out.getvalue()


def report_lines(record):
    for line in record["markdown"].splitlines():
        match=re.match(r"^(#{1,4}) (.+)$",line)
        if line.strip():
            yield (len(match[1]),match[2]) if match else (0,line)


def printable_html(record):
    def esc(v):
        return escape(str(v))
    if record["model"]=="本地自动报告":
        body=["<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>运营报告</title>",
              "<style>body{max-width:820px;margin:2em auto;font:15px/1.8 system-ui;color:#17243a;overflow-wrap:anywhere}"
              "h1,h2,h3,h4{color:#24476a;break-after:avoid}h4{margin-bottom:0}p{margin-top:.4em}"
              "@media print{button{display:none}body{margin:0}}</style>",
              '<button onclick="window.print()">打印 / 保存 PDF</button>']
        for level,line in report_lines(record):
            tag="h"+str(level) if level else "p"
            body.append(f"<{tag}>{esc(line)}</{tag}>")
        return "".join(body).encode("utf-8")+b"</html>"
    parts=["<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>MediaHub AI 运营报告</title>",
           "<style>body{font:14px/1.7 system-ui,sans-serif;max-width:940px;margin:24px auto;padding:20px;color:#17243a}"
           "h1,h2{color:#24476a}h2{margin-top:24px;font-size:18px}table{border-collapse:collapse;width:100%;margin:10px 0;font-size:12px}"
           "td,th{border:1px solid #d7e0e9;padding:7px;text-align:left;overflow-wrap:anywhere}th{background:#edf2f8}"
           "pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.8}button{padding:8px 14px}"
           "@media print{button{display:none}body{margin:0;max-width:none;padding:0}thead{display:table-header-group}tr{break-inside:avoid}h2{break-after:avoid}}</style>",
           "<button onclick='window.print()'>打印 / 保存 PDF</button><h1>AI 运营报告</h1>",
           "<p>模型："+esc(record["model"])+"</p><p>区间（UTC）："+esc(record["start"])+" — "+esc(record["end"])+"</p>",
           "<p>生成时间："+esc(record["created_at"])+"</p><h2>统计依据</h2>"]
    parts.extend("<p>"+esc(line)+"</p>" for line in notes(record["evidence"]))
    for title,headers,rows in sections(record["evidence"]):
        parts.append("<h2>"+esc(title)+"</h2><table><thead><tr>"+"".join("<th>"+esc(v)+"</th>" for v in headers)+"</tr></thead><tbody>")
        parts.extend("<tr>"+"".join("<td>"+esc(v)+"</td>" for v in row)+"</tr>" for row in rows)
        parts.append("</tbody></table>")
    parts.append("<h2>AI 分析</h2><pre>"+esc(record["markdown"])+"</pre></html>")
    return "".join(parts).encode("utf-8")
