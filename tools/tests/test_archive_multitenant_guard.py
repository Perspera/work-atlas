# -*- coding: utf-8 -*-
"""订单组存档多仓隔离测试（隔离临时库，不读真实业务库）。

覆盖：
- 16 仓原始行共存时，订单组存档只收集 WMWHSE1，并把 warehouse_code 显式写成 WMWHSE1；
- force 重存档只删除 WMWHSE1 的行，不碰其他仓（模拟未来数据）的行；
- 仅能看到其他仓的请求作用域下，快照不会把其他仓数据写进 WMWHSE1 存档，也不会清空旧档。
"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.archives import archive  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402


FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name
          + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def add_line(conn, wh, wave, group_no, amount=100.0):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, zone, "
        "doc_type, qty, amount, status, warehouse, warehouse_code, source, authority, fact_key, biz_date) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("2026-12-26", wave, "WMS-" + group_no, "00001", group_no, "测试经销商", "A", "销售出库",
         1, amount, "已完成", wh, wh, "wms_file", "legacy",
         "%s-%s-%s" % (wh, group_no, amount), "2026-12-26"),
    )


def main():
    tmp = tempfile.mkdtemp(prefix="archive_guard_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        d = "2026-12-26"
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, created_at) VALUES(?,?,?)",
            (d, "W11", "2026-12-26 08:00:00"),
        )
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_at) VALUES(?,?,?,?)",
            (d, "W22", "WMWHSE2", "2026-12-26 08:00:00"),
        )
        add_line(conn, "WMWHSE1", "W11", "G11", 100.0)
        add_line(conn, "WMWHSE1", "W11", "G11", 50.0)
        add_line(conn, "WMWHSE2", "W22", "G22", 999.0)

        # 1) 多仓原始行共存：存档只收 WH1 且显式写 warehouse_code
        res = archive.snapshot(conn, d, None, force=True)
        check("快照成功", res.get("ok") is True, res)
        rows = [dict(r) for r in conn.execute(
            "SELECT warehouse_code, group_no, lines, amount FROM daily_archive WHERE biz_date=?", (d,)
        )]
        check("只存 WMWHSE1 一组（不含 WMWHSE2 的 G22）",
              [(r["warehouse_code"], r["group_no"]) for r in rows] == [("WMWHSE1", "G11")], rows)
        check("组行数与金额来自 WH1 两行",
              rows and float(rows[0]["lines"]) == 2 and abs(float(rows[0]["amount"]) - 150.0) < 0.01, rows)

        # 2) 其他仓用户作用域下不能覆盖/污染 WMWHSE1 存档
        now = "2026-12-26 09:00:00"
        conn.execute("INSERT INTO wh_branch(name, code, note, created_at, updated_at) VALUES(?,?,?,?,?)",
                     ("沈阳分公司", "SY", "", now, now))
        bid = conn.execute("SELECT id FROM wh_branch WHERE code='SY'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE2'", (bid,))
        uid = auth.create_user(conn, "arch_wh2", "二仓用户", "Wh2@pass99", role="viewer")
        warehouses.set_user_branch(conn, uid, bid)
        user = auth.get_user(conn, uid)
        warehouses.install_session_scope(conn, user, tables=warehouses.SCOPE_TABLES)
        before = [dict(r) for r in conn.execute(
            "SELECT seq, group_no, lines, amount, archived_at FROM daily_archive WHERE biz_date=?", (d,)
        )]
        res2 = archive.snapshot(conn, d, user, force=True)
        after = [dict(r) for r in conn.execute(
            "SELECT seq, group_no, lines, amount, archived_at FROM daily_archive WHERE biz_date=?", (d,)
        )]
        check("其他仓用户快照为空、不成功", res2.get("ok") is False and res2.get("reason") == "empty", res2)
        check("其他仓用户无法清空/改写 WMWHSE1 存档", before == after, (res2, len(before), len(after)))
        warehouses.clear_session_scope(conn, warehouses.READ_SCOPE_TABLES)
        warehouses.clear_session_scope(conn, warehouses.SCOPE_TABLES)

        # 3) force 重存档只删 WH1 的行，其他仓（若未来写入）保留
        conn.execute(
            "INSERT INTO daily_archive(biz_date, seq, group_no, wave_no, dealer_short, lines, amount, "
            "included, archived_at, warehouse_code) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (d, 1, "Z22", "W22", "未来二仓", 1, 999.0, 1, now, "WMWHSE2"),
        )
        res3 = archive.snapshot(conn, d, None, force=True)
        check("force 重存档成功", res3.get("ok") is True, res3)
        left = sorted((r["warehouse_code"], r["group_no"]) for r in conn.execute(
            "SELECT warehouse_code, group_no FROM daily_archive WHERE biz_date=?", (d,)
        ))
        check("只替换 WH1，保留其他仓已有行",
              left == [("WMWHSE1", "G11"), ("WMWHSE2", "Z22")], left)

        # 4) SQL 层显式仓过滤可按仓取数（不依赖 TEMP VIEW）
        g11 = __import__("backend.domain.rules", fromlist=["order_groups"]).order_groups(
            conn, d, None, True, mode="live", included="all", warehouse_code="WMWHSE1")
        g22 = __import__("backend.domain.rules", fromlist=["order_groups"]).order_groups(
            conn, d, None, True, mode="live", included="all", warehouse_code="WMWHSE2")
        check("显式 WH1 过滤只返回 G11",
              [r["group_no"] for r in g11["rows"]] == ["G11"], g11.get("rows"))
        check("显式 WH2 过滤只返回 G22",
              [r["group_no"] for r in g22["rows"]] == ["G22"], g22.get("rows"))
    finally:
        if conn is not None:
            try:
                warehouses.clear_session_scope(conn, warehouses.READ_SCOPE_TABLES)
                warehouses.clear_session_scope(conn, warehouses.SCOPE_TABLES)
            except Exception:
                pass
            conn.close()
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        db._local.conn = old[2]
    if FAILS:
        print("FAILED: %s" % ", ".join(FAILS))
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
