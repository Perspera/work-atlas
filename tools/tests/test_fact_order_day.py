# -*- coding: utf-8 -*-
"""fact_order_day 隔离测试：单仓作用域 kpi → 日结事实 → R1 重算比对 → 订单侧 R8 空数据保护。

只建临时 SQLite，不联网、不碰正式库。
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
from backend.settlement import engine, facts_inbound, facts_order, ledger  # noqa: E402

D = "2026-12-29"
WH1 = "WMWHSE1"
WH2 = "WMWHSE8"


def _ship(conn, wh, group_no, wave_no, line_no, amount, pick_time=None, check_time=None, out_time=None,
          updated_at="2026-12-29 10:00:00", biz_date=D):
    conn.execute(
        "INSERT INTO ship_lines(warehouse_code, biz_date, order_date, wave_no, group_no, wms_no, line_no, "
        "dealer_full, doc_type, zone, part_code, part_name, qty, amount, status, wave_time, pick_time, "
        "check_time, out_time, pick_qty, out_qty, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (wh, biz_date, biz_date, wave_no, group_no, "WMS-" + group_no, line_no, "测试经销商", "销售出库",
         "A库区", "P1", "零件1", 2, amount, "已出库", D + " 08:00:00", pick_time, check_time, out_time,
         2 if pick_time else 0, 2 if out_time else 0, updated_at),
    )


def _make():
    tmp = tempfile.mkdtemp(prefix="fact_order_day_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute(db.DEALER_LOOKUP_DDL)
    # 生产库由 init_db 迁移补齐的列；直接 executescript(SCHEMA) 需手动补 rules.kpi 用到的三列。
    conn.execute("ALTER TABLE ship_lines ADD COLUMN pick_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN check_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN wave_person TEXT")
    conn.execute("INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority) VALUES (?,?,?,1,1)", (WH1, "广州", "s_wmwhse1"))
    conn.execute("INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority) VALUES (?,?,?,1,2)", (WH2, "贵州", "s_wmwhse8"))
    conn.execute("INSERT INTO wave_registry(biz_date, wave_no, deleted_at) VALUES (?, 'W1', NULL)", (D,))
    conn.execute("INSERT INTO tms_status(wave_no, status, carrier, group_no) VALUES ('W1', '已回传', '顺丰', 'G1')")
    # 广州：组 G1 两行（300 元），一行已拣/已复核/已出库，一行未作业
    _ship(conn, WH1, "G1", "W1", 1, 100.0, pick_time=D + " 09:00:00", check_time=D + " 09:10:00", out_time=D + " 09:20:00")
    _ship(conn, WH1, "G1", "W1", 2, 200.0)
    # 贵州同波次一行：不得混进广州作用域
    _ship(conn, WH2, "G2", "W1", 1, 999.0, updated_at="2026-12-29 11:00:00")
    conn.commit()
    return tmp, conn


def test_compute_order_day_scopes_warehouse_and_fields():
    tmp, conn = _make()
    try:
        m = facts_order.compute_order_day(conn, WH1, D)
        assert m["groups"] == 1 and m["lines"] == 2, m
        assert m["amount"] == 300.0, m
        assert m["picked"] == 1 and m["checked"] == 1 and m["out_lines"] == 1, m
        assert m["out_rate"] == 0.5 and m["picked_rate"] == 0.5 and m["checked_rate"] == 0.5, m
        assert m["ship_groups"] == 0 and m["ship_rate"] == 0.0, m
        assert m["waves"] == 1 and m["pending_waves"] == 0 and m["tms_waves"] == 1 and m["tms_rate"] == 1.0, m
        assert m["pending"] == 1, m
        m2 = facts_order.compute_order_day(conn, WH2, D)
        assert m2["groups"] == 1 and m2["lines"] == 1 and m2["amount"] == 999.0, m2
        # 计算后临时视图已清理，不残留到调用方连接
        left = conn.execute("SELECT name FROM sqlite_temp_master WHERE type='view'").fetchall()
        assert left == [], [r[0] for r in left]
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_run_settle_writes_fact_order_day_and_r1_passes():
    tmp, conn = _make()
    try:
        res = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester", now="2026-12-30 02:40:00")
        assert res["ok"] is True, res
        checks = res["checks"]
        by_name = {c["name"]: c for c in checks["checks"]}
        assert by_name["fact_order_day_row"]["ok"] is True, by_name["fact_order_day_row"]
        assert by_name["R1_kpi_vs_fact_order_day"]["ok"] is True, by_name["R1_kpi_vs_fact_order_day"]
        assert by_name["R1_kpi_vs_fact_order_day"]["skipped"] is False
        row = facts_order.get_order_day(conn, WH1, D, 1)
        assert row["groups"] == 1 and row["lines"] == 2 and row["amount"] == 300.0, row
        assert row["source_watermark"] == "2026-12-29 10:00:00", row
        payload = __import__("json").loads(row["payload"])
        assert payload["out_lines"] == 1 and payload["waves"] == 1, payload
        assert res["source_counts"]["fact_order_day"] == 1
        assert res["source_counts"]["order_lines"] == 2 and res["source_counts"]["order_groups"] == 1
        # 入库无源数据时入库事实为全 0（本次只验证订单侧口径）
        assert facts_inbound.get_inbound_day(conn, WH1, D, 1)["receive_lines"] == 0
        # 只结算了 WH1，而 WH2 当日有原始发运行却没有 current fact：R6 必须拦住 finalize。
        blockers = engine.finalize_blockers(conn, WH1, D, today=__import__("datetime").date(2027, 1, 10))
        assert any("R6_cross_warehouse_additivity" in b and "missing_fact_warehouses=WMWHSE8" in b for b in blockers), blockers
        # 补齐 WH2 后，各仓 current fact 的可加字段求和 = 全量 kpi；两仓都满足门禁即可 finalize。
        # 波次类字段是全局口径、比率不可加，均不参与求和。
        res2 = engine.run_settle(conn, WH2, D, trigger="manual", now="2026-12-30 02:41:00")
        assert res2["ok"] is True and res2["reconciled"] is True, res2
        assert engine.cross_warehouse_check(conn, D)["ok"] is True, engine.cross_warehouse_check(conn, D)
        blockers = engine.finalize_blockers(conn, WH1, D, today=__import__("datetime").date(2027, 1, 10))
        assert blockers == [], blockers
        st = engine.finalize_checked(conn, WH1, D, operator="tester", today=__import__("datetime").date(2027, 1, 10))
        assert st["status"] == "finalized", st
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_r8_orders_empty_guard_blocks_overwrite_and_keeps_old_revision():
    tmp, conn = _make()
    try:
        res1 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:40:00")
        assert res1["ok"] is True, res1
        # 源船运数据被误清空：新 revision 订单事实全 0，必须被 R8 订单侧拦住并补偿删除
        conn.execute("DELETE FROM ship_lines WHERE warehouse_code=?", (WH1,))
        conn.commit()
        res2 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:41:00")
        assert res2["ok"] is False, res2
        by_name = {c["name"]: c for c in res2["checks"]["checks"]}
        assert by_name["R8_empty_data_protection_orders"]["ok"] is False, by_name
        assert facts_order.get_order_day(conn, WH1, D, 2) is None
        state = ledger.get_settle_state(conn, WH1, D)
        assert state["status"] == "settled" and state["current_revision"] == 1, dict(state)
        assert facts_order.get_order_day(conn, WH1, D, 1)["lines"] == 2
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_compute_order_day_scopes_warehouse_and_fields,
             test_run_settle_writes_fact_order_day_and_r1_passes,
             test_r8_orders_empty_guard_blocks_overwrite_and_keeps_old_revision]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
