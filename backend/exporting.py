# -*- coding: utf-8 -*-
"""导出文件构建：CSV 字节与 XLSX 字节。

界面导出一律出 XLSX；行数超过 config 的 ``export_xlsx_max_rows`` 时由调用方
回退到这里的 CSV 构建函数。XLSX 用 openpyxl 的 write_only 模式逐行写入，
内存占用与行数成线性，不会把整张表拼成一个大字符串。
"""
import csv
import io

XLSX_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DEFAULT_XLSX_MAX_ROWS = 50000
MAX_CELL_TEXT = 32000
XLSX_FONT_NAME = "微软雅黑"
XLSX_MAX_COL_WIDTH = 60


def page_args(raw, cap=5000, default=50):
    """解析分页参数，返回 (是否不分页, 每页条数)。

    导出传 ``page_size=None``（或 <=0）表示不分页；界面请求仍按 1..cap 钳制。
    """
    if raw is None:
        return True, 0
    try:
        num = int(raw)
    except (TypeError, ValueError):
        num = default
    if num <= 0:
        return True, 0
    return False, max(1, min(cap, num))


def csv_bytes(rows):
    """按行生成 CSV（带 BOM，便于 Excel 直接打开）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def _display_width(value):
    text = "" if value is None else str(value)
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _cell_text(value, fmt=None):
    """按导出时使用的显示格式估算文本宽度。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        if fmt == "0.00" or (fmt == "auto" and not float(value).is_integer()):
            return "%.2f" % float(value)
        if float(value).is_integer():
            return str(int(value))
    return str(value)


def _wrapped_header_width(value):
    """表头折成两行时，较长一行所需的显示宽度。"""
    text = "" if value is None else str(value)
    parts = text.split()
    if len(parts) > 1:
        return max(_display_width(part) for part in parts)
    best = _display_width(text)
    for index in range(1, len(text)):
        best = min(best, max(_display_width(text[:index]), _display_width(text[index:])))
    return best


def _build_sheet(ws, rows, header=None, preamble=(), *,
                 formats=None, font_name=None, wrap_header=False,
                 header_height=None, scan_all=False, width_overrides=None):
    """在已创建的 write_only worksheet 上写入说明行 / 表头 / 数据行并设置冻结与列宽。

    ``width_overrides`` 为 {1 开始的列号: 固定列宽}，在自动列宽之后应用。
    """
    from itertools import islice

    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill("solid", fgColor="EEF1F4")
    head_font = Font(name=font_name, size=11, bold=True) if font_name else Font(bold=True)
    if wrap_header:
        center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    else:
        center = Alignment(vertical="center")

    def head_cell(value):
        cell = WriteOnlyCell(ws, value=value)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = center
        return cell

    # write_only 模式下写出第一行时列宽/冻结/行高就已定稿，之后再设置不会保存；
    # 所以先取前 100 行样本算宽度，再开始写。
    if scan_all:
        rows_list = rows if isinstance(rows, list) else list(rows)
        sample = rows_list
        rows_iter = iter(())
    else:
        rows_iter = iter(rows)
        sample = list(islice(rows_iter, 100))
    widths = {}
    if header:
        for idx, value in enumerate(header, start=1):
            width = _wrapped_header_width(value) if wrap_header else _display_width(value)
            widths[idx] = max(widths.get(idx, 0), width)
    for row in preamble:
        for idx, value in enumerate(row, start=1):
            fmt = formats[idx - 1] if formats and idx - 1 < len(formats) else None
            widths[idx] = max(widths.get(idx, 0), _display_width(_cell_text(value, fmt)))
    for row in sample:
        for idx, value in enumerate(row, start=1):
            fmt = formats[idx - 1] if formats and idx - 1 < len(formats) else None
            widths[idx] = max(widths.get(idx, 0), _display_width(_cell_text(value, fmt)))
    for idx, width in widths.items():
        ws.column_dimensions[get_column_letter(idx)].width = min(
            XLSX_MAX_COL_WIDTH, max(8, width + 2)
        )
    for idx, width in (width_overrides or {}).items():
        ws.column_dimensions[get_column_letter(idx)].width = width

    head_rows = (len(preamble) if preamble else 0) + (1 if header else 0)
    # write_only 模式下必须在写入任何行之前设置冻结窗格，否则保存后丢失
    ws.freeze_panes = "A%d" % (head_rows + 1)
    if header and header_height:
        ws.row_dimensions[(len(preamble) if preamble else 0) + 1].height = header_height

    if preamble:
        for line in preamble:
            ws.append(list(line))
    if header:
        ws.append([head_cell(value) for value in header])

    def append_row(row):
        cells = []
        for idx, value in enumerate(row):
            if isinstance(value, str) and len(value) > MAX_CELL_TEXT:
                value = value[:MAX_CELL_TEXT]
            fmt = formats[idx] if formats and idx < len(formats) else None
            if (fmt in ("auto", "0.00")
                    and isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and (fmt == "0.00" or not float(value).is_integer())):
                cell = WriteOnlyCell(ws, value=value)
                cell.number_format = "0.00"
                cells.append(cell)
            else:
                cells.append(value)
        ws.append(cells)

    for row in sample:
        append_row(row)
    for row in rows_iter:
        append_row(row)


def xlsx_bytes(sheet_name, rows, header=None, preamble=()):
    """生成单 sheet XLSX 字节。

    ``preamble`` 为表头前的说明行（如「业务日期 / 数据来源」），``header`` 为
    表头（加粗 + 底色 + 冻结），``rows`` 为数据行（None 写成空单元格）。
    """
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=str(sheet_name or "Sheet1")[:31])
    _build_sheet(ws, rows, header=header, preamble=preamble)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def xlsx_multi_sheet(sheets, *, formats=None, font_name=None,
                     wrap_header=False, header_height=None, scan_all=False,
                     width_overrides=None):
    """生成多 sheet XLSX 字节。

    ``sheets`` 为 [(sheet_name, rows, header, preamble), ...]；sheet_name 会
    去掉 Excel 禁止字符并截到 31 字符，同名自动加序号去重。
    ``width_overrides`` 为 {1 开始的列号: 固定列宽}。
    """
    import re

    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook(write_only=True)
    if font_name:
        wb._fonts[0] = Font(name=font_name, size=11)
    seen = set()
    for sheet_name, rows, header, preamble in sheets:
        base = re.sub(r"[\[\]:*?/\\]", "_", str(sheet_name or "Sheet"))[:31] or "Sheet"
        title = base
        index = 2
        while title in seen:
            title = "%s(%d)" % (base, index)
            index += 1
        seen.add(title)
        ws = wb.create_sheet(title=title)
        _build_sheet(ws, rows, header=header, preamble=preamble,
                     formats=formats, font_name=font_name,
                     wrap_header=wrap_header, header_height=header_height,
                     scan_all=scan_all, width_overrides=width_overrides)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
