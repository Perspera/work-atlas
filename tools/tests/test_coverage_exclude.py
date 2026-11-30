# -*- coding: utf-8 -*-
"""系统订单口径排除「缓发出库单」。

覆盖点：
- 今日订单量/金额（rules.coverage 的 today）不含缓发出库单；
- 待组波行数/金额（rules.pending_lines / pending_detail）不含缓发出库单；
- 登记覆盖率按排除后的分子/分母计算；
- 组件「今日订单量/金额」（widgets 的 coverage 数据集）同样排除；
- 原始发运明细仍保留缓发行，只是不进入系统订单口径。

用法：
    python tools/tests/test_coverage_exclude.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402
from backend.domain import widgets  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp(prefix="coverage_doc_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    biz = "2026-11-28"
    insert = (
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
        "zone, doc_type, qty, amount, status) VALUES(?,?,?,?,?,?,?,?,?,?,?)"
    )
    rows = [
        # 当天普通订单：2 行已成组
        (biz, "W1", "WMS-1", "1", "G1", "经销商甲", "A", "常规订单出库（RDC）", 1, 100.0, "未开始"),
        (biz, "W1", "WMS-2", "1", "G1", "经销商甲", "A", "常规订单出库（RDC）", 1, 200.0, "未开始"),
        # 缓发：有波次、无订单组
        (biz, "W1", "WMS-3", "1", "", "经销商甲", "A", "缓发出库单", 1, 500.0, "未开始"),
        # 缓发：无波次（旧口径会算进待组波）
        (biz, None, "WMS-4", "1", "", "经销商乙", "B", "缓发出库单", 1, 700.0, "外部创建"),
        # 普通订单：无波次，才是真正的待组波
        (biz, None, "WMS-5", "1", "", "经销商乙", "B", "常规订单出库（RDC）", 1, 50.0, "未开始"),
    ]
    for row in rows:
        conn.execute(insert, row)
    try:
        raw = conn.execute("SELECT COUNT(*) AS n FROM ship_lines").fetchone()["n"]
        check("原始发运明细保留缓发行", raw == 5, raw)

        cov = rules.coverage(conn, biz)
        check("今日订单行数排除缓发", cov["today"]["lines"] == 3, cov["today"])
        check("今日订单金额排除缓发", abs(cov["today"]["amount"] - 350.0) < 1e-6, cov["today"])
        check("待组波行数排除缓发", cov["pending"]["lines"] == 1, cov["pending"])
        check("待组波金额排除缓发", abs(cov["pending"]["amount"] - 50.0) < 1e-6, cov["pending"])
        check("登记覆盖率按排除后的口径", abs(cov["coverage_rate"] - 2.0 / 3.0) < 1e-9, cov["coverage_rate"])

        pending = rules.pending_detail(conn, biz)
        check("待组波明细不含缓发行", pending["lines"] == 1 and len(pending["rows"]) == 1, pending)
        check("待组波明细只留普通订单",
              bool(pending["rows"]) and pending["rows"][0]["doc_type"] == "常规订单出库（RDC）",
              pending["rows"])

        spec = {
            "dimension": "route",
            "metrics": ["rows", "amount"],
            "filter": {},
            "sort": {"by": "rows", "dir": "desc"},
            "limit": 10,
        }
        series = widgets._coverage_series(conn, biz, None, spec)
        values = {item["metric"]: item["values"] for item in series["series"]}
        check("coverage 组件行数排除缓发", values.get("rows") == [3], values)
        check("coverage 组件金额排除缓发（万元）",
              values.get("amount") == [0.04], values)
    finally:
        conn.close()

    if FAILS:
        print("失败：%d 项" % len(FAILS))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
