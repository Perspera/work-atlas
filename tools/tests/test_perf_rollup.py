# -*- coding: utf-8 -*-
"""S2 汇总立方体：发运日 KPI 汇总与明细对账、脏日期增量刷新、仓库范围隔离。"""
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend.core import db, warehouses  # noqa: E402
from backend.domain import rollup, rules  # noqa: E402


def _row(conn, biz_date, wave, group_no, warehouse, **kw):
    cols = {
        "biz_date": biz_date,
        "order_date": kw.get("order_date", biz_date),
        "wave_no": wave,
        "wms_no": kw.get("wms_no", "SO-" + group_no),
        "line_no": kw.get("line_no", "1"),
        "group_no": group_no,
        "warehouse_code": warehouse,
        "amount": kw.get("amount", 100.0),
        "qty": kw.get("qty", 2),
        "pick_time": kw.get("pick_time", ""),
        "check_time": kw.get("check_time", ""),
        "out_time": kw.get("out_time", ""),
        "status": kw.get("status", "已出库"),
    }
    names = ",".join(cols)
    marks = ",".join("?" * len(cols))
    conn.execute("INSERT INTO ship_lines(%s) VALUES(%s)" % (names, marks), list(cols.values()))


def main():
    work = tempfile.mkdtemp(prefix="wa_rollup_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        conn = db.init_db()
        D = "2026-12-30"
        for w, wh in (("W1", "WMWHSE1"), ("W2", "WMWHSE2")):
            conn.execute(
                "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_at) "
                "VALUES(?, ?, ?, ?)",
                (D, w, wh, db.now_str()),
            )
        # W1 三组：G1 两行（一行已拣已出，一行未作业）、G2 一行、无组号行不计入组
        _row(conn, D, "W1", "G1", "WMWHSE1", wms_no="S1", line_no="1",
             pick_time="2026-12-30 09:00:00", check_time="2026-12-30 09:10:00",
             out_time="2026-12-30 09:20:00")
        _row(conn, D, "W1", "G1", "WMWHSE1", wms_no="S2", line_no="1")
        _row(conn, D, "W1", "G2", "WMWHSE1", wms_no="S3", line_no="1",
             amount=50.0, out_time="2026-12-30 10:00:00")
        _row(conn, D, "W1", "", "WMWHSE1", wms_no="S4", line_no="1")
        _row(conn, D, "W2", "G3", "WMWHSE2", wms_no="S5", line_no="1", amount=200.0)

        kpi_all = rules.kpi(conn, D)
        diffs = rollup.reconcile_ship_kpi(conn, D)
        assert not diffs, diffs
        assert kpi_all["groups"] == 3, kpi_all
        assert kpi_all["lines"] == 4, kpi_all
        assert abs(kpi_all["amount"] - 450.0) < 1e-6, kpi_all
        assert kpi_all["out"] == 2, kpi_all

        # 覆盖：G1 行数改 5、金额改 500，移出 G2
        conn.execute(
            "INSERT INTO order_overrides(biz_date, group_no, lines_override, amount_override, include_flag) "
            "VALUES(?,?,?,?,?)", (D, "G1", 5, 500.0, 1),
        )
        conn.execute(
            "INSERT INTO order_overrides(biz_date, group_no, include_flag) VALUES(?,?,0)", (D, "G2"),
        )
        kpi2 = rules.kpi(conn, D)
        assert kpi2["groups"] == 2, kpi2
        assert kpi2["lines"] == 6, kpi2  # G1=5 + G3=1
        assert abs(kpi2["amount"] - 700.0) < 1e-6, kpi2  # G1=500 + G3=200
        assert not rollup.reconcile_ship_kpi(conn, D)

        # 更新一行（已拣/已出）触发脏日期重算
        conn.execute(
            "UPDATE ship_lines SET pick_time='2026-12-30 11:00:00', "
            "check_time='2026-12-30 11:10:00', out_time='2026-12-30 11:20:00' "
            "WHERE wms_no='S2'"
        )
        kpi3 = rules.kpi(conn, D)
        assert kpi3["picked"] == 2 and kpi3["out"] == 2, kpi3
        assert not rollup.reconcile_ship_kpi(conn, D)

        # 删除一行后对账仍一致
        conn.execute("DELETE FROM ship_lines WHERE wms_no='S5'")
        kpi4 = rules.kpi(conn, D)
        assert kpi4["groups"] == 1 and kpi4["lines"] == 5, kpi4
        assert abs(kpi4["amount"] - 500.0) < 1e-6, kpi4
        assert not rollup.reconcile_ship_kpi(conn, D)

        # 仓库范围隔离：只挂 WMWHSE1 视图时只统计该仓
        conn.execute(
            "INSERT INTO ship_lines(biz_date, order_date, wave_no, wms_no, line_no, group_no, "
            "warehouse_code, amount, qty) VALUES(?,?,?,?,?,?,?,?,?)",
            (D, D, "W2", "S6", "1", "G6", "WMWHSE2", 88.0, 1),
        )
        warehouses.install_codes_scope(conn, ["WMWHSE1"], tables=warehouses.READ_SCOPE_TABLES)
        kpi_w1 = rules.kpi(conn, D)
        assert kpi_w1["groups"] == 1 and kpi_w1["lines"] == 5, kpi_w1
        warehouses.clear_session_scope(conn, warehouses.READ_SCOPE_TABLES)
        kpi_all2 = rules.kpi(conn, D)
        assert kpi_all2["groups"] == 2 and kpi_all2["lines"] == 6, kpi_all2
        assert not rollup.reconcile_ship_kpi(conn, D)
        print("test_perf_rollup: passed")
    finally:
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
