# -*- coding: utf-8 -*-
"""扫描时跳过运输单状态表：TMS 文件不再导入，历史数据保持不动。

用法：
    python tools/tests/test_ingest_tms_skip.py
"""
import os
import sqlite3
import sys
import tempfile
import shutil

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.collect import ingest  # noqa: E402
from backend.core import db  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _fresh_db(path):
    conn = sqlite3.connect(path, timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    return conn


def main():
    tmp = tempfile.mkdtemp(prefix="ingest_tms_skip_")
    try:
        with open(os.path.join(tmp, "tms.csv"), "w", encoding="utf-8-sig", newline="") as fh:
            fh.write("外部单号（波次号）,状态,承运商,订单组号\n")
            fh.write("W-TMS-1,已释放,顺丰,G-1\n")
        with open(os.path.join(tmp, "ship.csv"), "w", encoding="utf-8-sig", newline="") as fh:
            fh.write("订单日期,波次号,订单组号,备件编码,备件名称,订单数量,金额,出库时间\n")
            fh.write("2099-01-02,W-SHIP-1,G-1,P-1,测试件,1,10,\n")

        conn = _fresh_db(os.path.join(tmp, "dashboard.db"))
        report = ingest.scan(conn, {"source_dirs": [tmp]}, force=True, verbose=False)
        check("扫描不报错", report.get("errors") == [], report.get("errors"))
        check("跳过 1 个运输单文件", report.get("skipped_tms") == 1, report.get("skipped_tms"))
        tms = conn.execute("SELECT COUNT(*) AS c FROM tms_status").fetchone()["c"]
        check("运输单状态表不再写入", tms == 0, tms)
        ships = conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"]
        check("发运表仍正常导入", ships == 1, ships)
        tms_files = conn.execute(
            "SELECT COUNT(*) AS c FROM source_files WHERE kind LIKE '%tms%'"
        ).fetchone()["c"]
        check("文件台账不登记的运输单文件", tms_files == 0, tms_files)
        kinds = report.get("kinds") or {}
        check("导入类型只有发运表", list(kinds) == ["ship"], kinds)
        conn.close()

        if FAILS:
            print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
            return 1
        print("\n全部通过。")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
