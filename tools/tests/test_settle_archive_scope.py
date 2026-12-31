# -*- coding: utf-8 -*-
"""R3/R4 分仓归档对账 + 迁移/兼容/幂等隔离测试。

只使用临时 SQLite，不连接、不修改 data/dashboard.db。
"""
import datetime
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.domain import battery  # noqa: E402
from backend.archives import battery_archive, labor_archive  # noqa: E402
from backend.settlement import engine  # noqa: E402

WH1 = "WMWHSE1"
WH2 = "WMWHSE2"
D = "2026-12-20"


def _ins_inbound(conn, wh, recv_no, date, person):
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, "
        "recv_date, recv_time, put_date, put_time, recv_person, put_person, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (wh, recv_no, "A1", 1, 0, date, date + " 09:00:00", None, None, person, None,
         date + " 09:00:00"),
    )


def _ins_ship(conn, wh, wms_no, group_no, part_code, date):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
        "part_code, part_name, qty, amount, pick_time, check_time, out_time, warehouse_code, "
        "biz_date, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (date, "W1", wms_no, "1", group_no, "测试经销商", part_code,
         "动力电池总成", 2, 100, date + " 09:00:00", date + " 09:10:00",
         date + " 09:20:00", wh, date, date + " 09:20:00"),
    )


def _check(res, name):
    return {c["name"]: c for c in res["checks"]["checks"]}[name]


def test_legacy_migration_defaults_and_pk_idempotent():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(
            "CREATE TABLE daily_archive(biz_date TEXT, group_no TEXT, PRIMARY KEY(biz_date, group_no));"
            "CREATE TABLE labor_archive(biz_date TEXT, person TEXT, role TEXT, "
            "PRIMARY KEY(biz_date, person, role));"
            "CREATE TABLE battery_daily_archive(biz_date TEXT, order_date TEXT, group_no TEXT, "
            "part_code TEXT, PRIMARY KEY(biz_date, order_date, group_no, part_code));"
            "CREATE TABLE outbound_archive_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "biz_date TEXT, sha256 TEXT);"
            "CREATE TABLE battery_confirmations(order_date TEXT, reg_date TEXT, group_no TEXT, "
            "part_code TEXT, confirmed_by INTEGER, confirmed_at TEXT, "
            "PRIMARY KEY(order_date, group_no, part_code));"
            "INSERT INTO daily_archive VALUES('2026-12-20','G1');"
            "INSERT INTO labor_archive VALUES('2026-12-20','张三','pick');"
            "INSERT INTO battery_daily_archive VALUES('2026-12-20','2026-12-20','G1','P1');"
            "INSERT INTO outbound_archive_snapshots(biz_date, sha256) VALUES('2026-12-20','abc');"
            "INSERT INTO battery_confirmations VALUES('2026-12-20','2026-12-20','G1','P1',1,'t');"
        )
        db._migrate_archive_scope(conn)
        db._migrate_archive_scope(conn)  # 幂等重跑
        for table in ("daily_archive", "labor_archive", "battery_daily_archive",
                      "battery_confirmations", "outbound_archive_snapshots"):
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)]
            assert "warehouse_code" in cols, (table, cols)
        for table in ("labor_archive", "battery_daily_archive", "battery_confirmations"):
            pk = [r["name"] for r in sorted(
                [r for r in conn.execute("PRAGMA table_info(%s)" % table) if r["pk"]],
                key=lambda r: r["pk"],
            )]
            assert "warehouse_code" in pk, (table, pk)
        assert [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM labor_archive")] == [WH1]
        assert [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM battery_daily_archive")] == [WH1]
        assert [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM battery_confirmations")] == [WH1]
        seq = conn.execute("SELECT seq FROM battery_daily_archive").fetchone()["seq"]
        assert seq == 0, seq
        # 新 PK 允许同一天另一仓写入同一业务键，旧行仍在
        conn.execute("INSERT INTO battery_confirmations(order_date, reg_date, group_no, part_code, "
                     "confirmed_by, confirmed_at, warehouse_code) VALUES(?,?,?,?,?,?,?)",
                     (D, D, "G1", "P1", 2, "t2", WH2))
        conn.execute("INSERT INTO battery_daily_archive(biz_date, order_date, group_no, part_code, warehouse_code) "
                     "VALUES(?,?,?,?,?)", (D, D, "G1", "P1", WH2))
        conn.execute("INSERT INTO labor_archive(biz_date, person, role, warehouse_code) VALUES(?,?,?,?)",
                     (D, "张三", "pick", WH2))
        assert conn.execute("SELECT COUNT(*) AS c FROM battery_confirmations").fetchone()["c"] == 2
        assert conn.execute("SELECT COUNT(*) AS c FROM battery_daily_archive").fetchone()["c"] == 2
        assert conn.execute("SELECT COUNT(*) AS c FROM labor_archive").fetchone()["c"] == 2
    finally:
        conn.close()


def test_r3_r4_per_warehouse_match_mismatch_and_finalize_gate():
    tmp = tempfile.mkdtemp(prefix="settle_archive_scope_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        # 工作台基础数据
        conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0)")
        conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
        # 两个仓同一业务日的入库来源
        _ins_inbound(conn, WH1, "R1", D, "张三")
        _ins_inbound(conn, WH2, "R2", D, "李四")
        # 两仓同一个电池候选键；只为 WH1 登记
        _ins_ship(conn, WH1, "S1", "G1", "BP1", D)
        _ins_ship(conn, WH2, "S2", "G1", "BP1", D)
        conn.commit()
        conf = battery.confirm(conn, [{"order_date": D, "group_no": "G1", "part_code": "BP1",
                                       "warehouse_code": WH1}], 1)
        assert conf["confirmed"] == 1 and conf["skipped"] == 0, conf
        conn.execute("UPDATE battery_confirmations SET reg_date=?", (D,))
        rows1 = battery.rows(conn, "", "", "", "", 1, 100, True, order_from=D, order_to=D,
                             warehouse_code=WH1)["rows"]
        rows2 = battery.rows(conn, "", "", "", "", 1, 100, True, order_from=D, order_to=D,
                             warehouse_code=WH2)["rows"]
        assert len(rows1) == 1 and rows1[0]["confirmed"] == 1, rows1
        assert len(rows2) == 1 and rows2[0]["confirmed"] == 0, rows2

        # 先按仓生成 R3/R4 归档；重复强制快照不得产生重复行
        s1 = labor_archive.snapshot(conn, D, None, force=True, warehouse_code=WH1)
        assert s1["ok"], s1
        labor_count = conn.execute(
            "SELECT COUNT(*) AS c FROM labor_archive WHERE biz_date=? AND warehouse_code=?",
            (D, WH1),
        ).fetchone()["c"]
        assert labor_count > 0, labor_count
        labor_archive.snapshot(conn, D, None, force=True, warehouse_code=WH1)
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM labor_archive WHERE biz_date=? AND warehouse_code=?",
            (D, WH1),
        ).fetchone()["c"] == labor_count
        b1 = battery_archive.snapshot(conn, D, None, force=True, warehouse_code=WH1)
        assert b1["ok"], b1
        bat_count = conn.execute(
            "SELECT COUNT(*) AS c FROM battery_daily_archive WHERE biz_date=? AND warehouse_code=?",
            (D, WH1),
        ).fetchone()["c"]
        assert bat_count == 1, bat_count
        battery_archive.snapshot(conn, D, None, force=True, warehouse_code=WH1)
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM battery_daily_archive WHERE biz_date=? AND warehouse_code=?",
            (D, WH1),
        ).fetchone()["c"] == bat_count

        res = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester",
                                now="2026-12-31 09:00:00")
        assert res["ok"] is True and res["run"]["status"] == "done", res
        r3, r4 = _check(res, "R3_labor_archive_vs_fact"), _check(res, "R4_battery_archive_vs_fact")
        assert r3["ok"] is True and r3["not_applicable"] is False, r3
        assert r4["ok"] is True and r4["not_applicable"] is False, r4
        assert res["finalize_ready"] is True, res["checks"]["summary"]

        # 破坏本仓归档 → R3/R4 均判差异；provisional 结算仍可 done，但 finalize 必须被阻塞
        conn.execute("UPDATE labor_archive SET rows=rows+1 WHERE biz_date=? AND warehouse_code=? "
                     "AND person='张三' AND role='receive'", (D, WH1))
        conn.execute("UPDATE battery_daily_archive SET qty=qty+1 WHERE biz_date=? AND warehouse_code=?",
                     (D, WH1))
        conn.commit()
        res2 = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester",
                                 now="2026-12-31 09:05:00")
        assert res2["ok"] is True and res2["run"]["status"] == "done", res2
        assert res2["finalize_ready"] is False, res2["checks"]["summary"]
        r3b, r4b = _check(res2, "R3_labor_archive_vs_fact"), _check(res2, "R4_battery_archive_vs_fact")
        assert r3b["ok"] is False and "mismatches=" in r3b["detail"], r3b
        assert r4b["ok"] is False and "qty" in r4b["detail"], r4b
        blockers = engine.finalize_blockers(conn, WH1, D, today=datetime.date(2026, 12, 31),
                                            now="2026-12-31 09:10:00")
        assert any("R3_labor_archive_vs_fact" in b for b in blockers), blockers
        assert any("R4_battery_archive_vs_fact" in b for b in blockers), blockers
        try:
            engine.finalize_checked(conn, WH1, D, operator="tester",
                                    today=datetime.date(2026, 12, 31), now="2026-12-31 09:10:00")
            raise AssertionError("R3/R4 差异时 finalize_checked 应抛错")
        except engine.SettlementEngineError:
            pass

        # 无归档仓：不得假 match；N/A 且明细标出源行数；也不因 R3/R4 名称阻塞 finalize
        res_w2 = engine.run_settle(conn, WH2, D, trigger="manual", operator="tester",
                                   now="2026-12-31 09:00:00")
        assert res_w2["ok"] is True and res_w2["run"]["status"] == "done", res_w2
        r3w, r4w = _check(res_w2, "R3_labor_archive_vs_fact"), _check(res_w2, "R4_battery_archive_vs_fact")
        assert r3w["ok"] is None and r3w["not_applicable"] is True, r3w
        assert r4w["ok"] is None and r4w["not_applicable"] is True, r4w
        assert "source_rows=" in r3w["detail"] and "source_rows=0" in r4w["detail"], (r3w, r4w)
        blockers_w2 = engine.finalize_blockers(conn, WH2, D, today=datetime.date(2026, 12, 31),
                                               now="2026-12-31 09:10:00")
        assert not any("R3_labor_archive_vs_fact" in b or "R4_battery_archive_vs_fact" in b
                       for b in blockers_w2), blockers_w2

        # R5 已进入分仓对账范围：无快照的仓日明确标 not_applicable，不伪造通过
        r5 = _check(res_w2, "R5_pms_metric_daily")
        assert r5["not_applicable"] is True and r5["ok"] is None and not r5.get("deferred") and r5["out_of_scope"] is False, r5

        # 再次重跑同仓日：归档重算/对账幂等，不因重跑改变行数
        res3 = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester",
                                 now="2026-12-31 09:20:00")
        assert res3["run"]["status"] == "done"
        assert conn.execute("SELECT COUNT(*) AS c FROM battery_daily_archive WHERE warehouse_code=?",
                            (WH1,)).fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM labor_archive WHERE warehouse_code=?",
                            (WH1,)).fetchone()["c"] == labor_count
    finally:
        if conn is not None:
            conn.close()
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        db._local.conn = old[2]


def main():
    tests = [
        ("旧归档迁移默认值/PK/幂等", test_legacy_migration_defaults_and_pk_idempotent),
        ("R3/R4 分仓对账、差异与 finalize 门", test_r3_r4_per_warehouse_match_mismatch_and_finalize_gate),
    ]
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception as exc:
            print("FAIL", name, exc)
            import traceback
            traceback.print_exc()
            return 1
    print("ALL PASS (%d)" % len(tests))
    return 0


if __name__ == "__main__":
    sys.exit(main())
