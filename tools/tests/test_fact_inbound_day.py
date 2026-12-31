# -*- coding: utf-8 -*-
"""M4 `fact_inbound_day`（仓×业务日收货上架事实）隔离测试。

临时 SQLite + db.SCHEMA，不联网、不碰正式库。口径与 `rules.inbound_day_stats` 对齐：
收货按 recv_date 归日、上架按 put_date 归日，金额 = 数量 × part_master.price（缺失按 0）。
"""
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.settlement import facts_inbound  # noqa: E402
from backend.settlement.facts_inbound import InboundFactError  # noqa: E402

D = "2026-12-28"
D1 = "2026-12-27"
WH1 = "WMWHSE1"
WH2 = "WMWHSE8"


def _make_db(tmp):
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 2.5)")
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A2', 0)")
    rows = [
        # wh, recv_no, part, qty_recv, qty_put, recv_date, put_date, supplier, recv_person, put_person
        (WH1, "R1", "A1", 10, 6, D, D, "SUP1", "张三", "李四"),
        (WH1, "R2", "A2", 5, 0, D, D, "SUP2", "张三", ""),
        (WH1, "R1", "A1", 2, 0, D, D, "SUP1", "张三", "李四"),
        (WH1, "", "", 1, None, D, None, "", "", None),
        (WH1, " R2 ", " A1 ", 1, None, D, None, " SUP2 ", " 张三 ", None),
        # 只上架在 D、收货在 D1 的行：计入 D 上架，不计入 D 收货
        (WH1, "R3", "A1", 4, 3, D1, D, "SUP3", "李四", "王五"),
        # 另一仓同一天：不得混入 wh1
        (WH2, "R1", "A1", 100, 100, D, D, "SUP1", "张三", "李四"),
        # 日期为空：不归任何日
        (WH1, "R9", "A1", 7, 7, None, None, "SUP9", "张三", "李四"),
        # D1 的 wh1 行
        (WH1, "R8", "A1", 7, 7, D1, D1, None, "张三", "李四"),
    ]
    for r in rows:
        conn.execute(
            "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, put_date, "
            "supplier, recv_person, put_person) VALUES (?,?,?,?,?,?,?,?,?,?)",
            r,
        )
    conn.commit()
    return conn, path


def _expect_error(fn, contains):
    try:
        fn()
    except InboundFactError as exc:
        assert contains in str(exc), "错误信息不含 %r：%s" % (contains, exc)
        return
    raise AssertionError("应抛出 InboundFactError（含 %r）" % (contains,))


def test_compute_matches_expected():
    tmp = tempfile.mkdtemp(prefix="fact_inbound_")
    try:
        conn, _ = _make_db(tmp)
        m = facts_inbound.compute_inbound_day(conn, WH1, D)
        assert m == {
            "receive_lines": 5, "receive_qty": 19.0, "receive_amount": 32.5,
            "putaway_lines": 4, "putaway_qty": 9.0, "putaway_amount": 22.5,
            # 上架单号：R1/R2/R3（R2 的 put_date=D 且 qty_put=0，按现有 inbound_day_stats 口径仍算一行上架）
            "receive_orders": 2, "putaway_orders": 3, "suppliers": 2, "parts": 2,
        }, m
        # D1：wh1 的 R8（收7上7）+ R3 的收货部分（件 A1，收 4）
        m1 = facts_inbound.compute_inbound_day(conn, WH1, D1)
        assert m1["receive_lines"] == 2 and m1["receive_qty"] == 11.0
        assert m1["receive_amount"] == 27.5 and m1["receive_orders"] == 2
        assert m1["suppliers"] == 1 and m1["parts"] == 1  # SUP3 + 空供应商不计；A1 去重
        assert m1["putaway_lines"] == 1 and m1["putaway_qty"] == 7.0 and m1["putaway_orders"] == 1
        # wh2 隔离
        m2 = facts_inbound.compute_inbound_day(conn, WH2, D)
        assert m2["receive_lines"] == 1 and m2["receive_qty"] == 100.0 and m2["receive_amount"] == 250.0
        assert m2["putaway_lines"] == 1 and m2["putaway_qty"] == 100.0 and m2["putaway_amount"] == 250.0
        # 空日 → 全 0
        mz = facts_inbound.compute_inbound_day(conn, WH1, "2026-01-01")
        assert all(float(v) == 0.0 for v in mz.values()), mz
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_store_and_revisions():
    tmp = tempfile.mkdtemp(prefix="fact_inbound_")
    try:
        conn, _ = _make_db(tmp)
        assert facts_inbound.get_inbound_day(conn, WH1, D) is None
        row1 = facts_inbound.rebuild_inbound_day(conn, WH1, D, now="2026-12-30 01:30:00")
        assert row1["revision"] == 1 and row1["status"] == "provisional"
        assert row1["computed_at"] == "2026-12-30 01:30:00" and row1["settled_at"] is None
        assert row1["receive_lines"] == 5 and row1["putaway_lines"] == 4
        # 新到一行业务数据 → 自动生成 revision 2，不覆盖 rev1
        conn.execute(
            "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, put_date, supplier) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (WH1, "R10", "A1", 5, None, D, None, ""),
        )
        conn.commit()
        row2 = facts_inbound.rebuild_inbound_day(conn, WH1, D, now="2026-12-30 02:10:00")
        assert row2["revision"] == 2
        assert row2["receive_lines"] == 6 and row2["receive_qty"] == 24.0 and row2["receive_amount"] == 45.0
        assert row2["receive_orders"] == 3 and row2["suppliers"] == 2 and row2["parts"] == 2
        assert row2["putaway_lines"] == 4 and row2["putaway_qty"] == 9.0 and row2["putaway_amount"] == 22.5
        old = facts_inbound.get_inbound_day(conn, WH1, D, revision=1)
        assert old["receive_lines"] == 5 and old["receive_qty"] == 19.0 and old["receive_amount"] == 32.5
        assert facts_inbound.get_inbound_day(conn, WH1, D)["revision"] == 2
        # 同 revision 重算：幂等覆盖（行数仍 2），computed_at 更新
        again = facts_inbound.rebuild_inbound_day(conn, WH1, D, revision=2, now="2026-12-30 02:11:00")
        assert again["revision"] == 2 and again["computed_at"] == "2026-12-30 02:11:00"
        cnt = conn.execute("SELECT COUNT(*) FROM fact_inbound_day WHERE warehouse_code=? AND biz_date=?", (WH1, D)).fetchone()[0]
        assert cnt == 2, cnt
        # 显式写入 finalized 状态
        row_fin = facts_inbound.store_inbound_day(conn, WH1, D, 2, row2, status="finalized", now="2026-12-31 01:40:00")
        assert row_fin["status"] == "finalized" and row_fin["computed_at"] == "2026-12-31 01:40:00"
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_validation_and_errors():
    tmp = tempfile.mkdtemp(prefix="fact_inbound_")
    try:
        conn, _ = _make_db(tmp)
        _expect_error(lambda: facts_inbound.compute_inbound_day(conn, "", D), "不能为空")
        _expect_error(lambda: facts_inbound.compute_inbound_day(conn, WH1, "2026/12/28"), "YYYY-MM-DD")
        _expect_error(lambda: facts_inbound.compute_inbound_day(conn, WH1, "2026-02-30"), "合法日期")
        _expect_error(lambda: facts_inbound.rebuild_inbound_day(conn, WH1, D, revision=0), "正整数")
        _expect_error(lambda: facts_inbound.rebuild_inbound_day(conn, WH1, D, revision="x"), "正整数")
        _expect_error(lambda: facts_inbound.store_inbound_day(conn, WH1, D, 1, {}, status="done"), "provisional")
        # 失败不留下脏行（校验在写库前）
        assert facts_inbound.get_inbound_day(conn, WH1, D) is None
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_compute_matches_expected, test_store_and_revisions, test_validation_and_errors]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
