# -*- coding: utf-8 -*-
"""备件主数据（调拨价）解析与导入测试。

用 openpyxl 现场生成小体积 xlsx（多 sheet、重复 SKU、零价、空行、别名表头），
在临时库副本上跑 ingest.import_part_master，不碰 data/dashboard.db。
"""
import io
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

import openpyxl  # noqa: E402

from backend.core import db  # noqa: E402
from backend.collect import ingest  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def write_sample(path):
    book = openpyxl.Workbook()
    first = book.active
    first.title = "sheet_1"
    first.append(["备件编码", "备件名称", "备注", "调拨价", "零售价"])
    first.append(["SKU-A", "备件 A", "", 10.0, 20.0])
    first.append(["SKU-B", "备件 B", "", 0, 0])
    first.append([None, "没有编码的行", "", 5.0, 0])
    first.append(["SKU-C", "备件 C", "", "12.5", 0])
    first.append(["SKU-A", "备件 A 重复行", "", 11.0, 0])
    second = book.create_sheet("sheet_2")
    second.append(["备件编码", "备件名称", "单价"])
    second.append(["SKU-D", "备件 D", 7])
    second.append(["SKU-E", "备件 E", None])
    book.save(path)


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    real_db = os.path.join(BASE, "data", "dashboard.db")
    tmp_path = os.path.join(scratch, "test_part_master_%s.db" % os.getpid())
    xlsx = os.path.join(scratch, "备件主数据_test_%s.xlsx" % os.getpid())
    for path in (tmp_path, xlsx):
        if os.path.exists(path):
            os.unlink(path)
    src = sqlite3.connect("file:%s?mode=ro" % real_db.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(tmp_path)
    src.backup(dst)
    dst.close()
    src.close()

    db.DB_PATH = tmp_path
    db.DATA_DIR = os.path.dirname(tmp_path)
    db._local.conn = None
    conn = db.init_db()

    try:
        write_sample(xlsx)
        book = openpyxl.load_workbook(xlsx, read_only=True)
        check("样本两个 sheet", len(book.sheetnames) == 2, book.sheetnames)
        book.close()

        progress = []
        result = ingest.import_part_master(conn, xlsx, progress=lambda payload: progress.append(payload))
        conn.commit()
        check("导入行数（去重后的 SKU）", result["imported"] == 5, result)
        check("空价计为跳过", result["skipped"] == 1, result)
        check("总 SKU 数正确（空价的 SKU-E 不入库）", result["total_skus"] == 4, result["total_skus"])
        check("进度回调被调用", bool(progress), progress[:1])

        rows = {
            row["sku"]: (row["price"], row["part_name"])
            for row in conn.execute("SELECT sku, price, part_name FROM part_master")
        }
        check("调拨价写入", rows.get("SKU-A", (None,))[0] == 11.0, rows.get("SKU-A"))
        check("重复 SKU 后写覆盖", rows.get("SKU-A", (None, ""))[1] == "备件 A 重复行", rows.get("SKU-A"))
        check("文本价格可解析", rows.get("SKU-C", (None,))[0] == 12.5, rows.get("SKU-C"))
        check("零价保留", rows.get("SKU-B", (None,))[0] == 0.0, rows.get("SKU-B"))
        check("别名表头（单价）可识别", rows.get("SKU-D", (None,))[0] == 7.0, rows.get("SKU-D"))
        check("空编码行被忽略", all(sku and str(sku).strip() for sku in rows), rows)

        # 再次导入应全部是更新而不是新增
        again = ingest.import_part_master(conn, xlsx)
        conn.commit()
        check("重复导入幂等", again["imported"] == 5 and again["total_skus"] == 4, again)

        # 目录扫描选最新文件
        found = ingest.find_part_master_file([scratch])
        check("按文件名找到主数据", found is not None and os.path.basename(found).startswith("备件主数据"),
              found)
        check("业务报表不会被识别成主数据",
              not ingest.is_part_master_name("【入库】收货上架跟踪-2026-11-18.xlsx"))
        check("主数据文件名被扫描跳过", ingest.is_part_master_name("备件主数据20261031100538.xlsx"))
    finally:
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            path = tmp_path + suffix
            if os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        if os.path.exists(xlsx):
            try:
                os.unlink(xlsx)
            except OSError:
                pass

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
