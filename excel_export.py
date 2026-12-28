# -*- coding: utf-8 -*-
"""通用表格导出：优先 Excel(.xlsx)，不可用时自动退回 CSV(.csv)"""
import csv


def has_excel():
    try:
        import openpyxl  # noqa
        return True
    except Exception:
        return False


def export_xlsx(path, headers, rows, sheet_title="Sheet1"):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = str(sheet_title or "Sheet1")[:31]
    ws.append(list(headers))
    header_fill = PatternFill("solid", fgColor="2563EB")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
    for r in rows:
        ws.append(list(r))
    for i, h in enumerate(headers, 1):
        width = max(10, min(42, len(str(h)) * 2 + 4))
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    wb.save(path)


def export_csv(path, headers, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(list(headers))
        for r in rows:
            w.writerow(list(r))


def export_auto(path, headers, rows, sheet_title="Sheet1"):
    """按文件扩展名导出；返回实际使用的格式 ('xlsx'/'csv')"""
    if path.lower().endswith(".xlsx") and has_excel():
        export_xlsx(path, headers, rows, sheet_title=sheet_title)
        return "xlsx"
    export_csv(path, headers, rows)
    return "csv"
