# -*- coding: utf-8 -*-
"""导出助手单元测试：分页参数解析、CSV 编码、XLSX 结构（表头样式/冻结/列宽）。

用法：
    python tools/tests/test_exporting.py
"""
import io
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend import exporting  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    check("page_args(None/0) 表示不分页", exporting.page_args(None) == (True, 0)
          and exporting.page_args(0) == (True, 0))
    check("page_args 空串/非法值回落默认 50", exporting.page_args("") == (False, 50)
          and exporting.page_args("abc") == (False, 50))
    check("page_args 超过上限钳制到 cap", exporting.page_args(99999, 5000) == (False, 5000))
    check("page_args 正常值原样返回", exporting.page_args(30) == (False, 30))

    csv = exporting.csv_bytes([["a", None, 1], ["中文", 2.5, None]])
    check("CSV 带 BOM（Excel 直接打开）", csv[:3] == b"\xef\xbb\xbf")
    check("CSV 空值写成空串", csv.decode("utf-8-sig") == "a,,1\r\n中文,2.5,\r\n")

    body = exporting.xlsx_bytes(
        "测试表", [[1, "地址信息"], [2, None]],
        header=["行数", "地址"], preamble=[["业务日期", "2099-01-02"]],
    )
    check("XLSX 文件头是 PK", body[:2] == b"PK")
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(body)).active
    check("sheet 名切片到 31 字符", ws.title == "测试表")
    check("数据前两行（说明+表头）冻结", ws.freeze_panes == "A3")
    check("表头加粗且有底色", ws.cell(row=2, column=1).font.bold
          and ws.cell(row=2, column=1).fill.fgColor.rgb == "00EEF1F4")
    check("说明行与数据行内容正确",
          ws.cell(row=1, column=2).value == "2099-01-02"
          and ws.cell(row=2, column=1).value == "行数"
          and ws.cell(row=3, column=1).value == 1
          and ws.cell(row=4, column=2).value is None)
    check("列宽按内容放大", ws.column_dimensions["B"].width >= 8)

    # 只有表头也能导出，冻结落在表头下一行
    only_head = exporting.xlsx_bytes("空表", [], header=["A", "B"])
    ws2 = load_workbook(io.BytesIO(only_head)).active
    check("空数据时冻结在表头下一行", ws2.freeze_panes == "A2" and ws2.max_row == 1)

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
