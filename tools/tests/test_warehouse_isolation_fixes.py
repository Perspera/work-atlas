"""仓库隔离修复回归：波次/覆盖/缓存/电池/计划权限。

运行：python tools/tests/test_warehouse_isolation_fixes.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend.core import auth, db, perms, warehouses as wh  # noqa: E402
from backend.domain import battery, rules  # noqa: E402

D = "2026-12-31"


def _insert_line(conn, wh_code, wave, group, person="张三", pick_time=None):
    conn.execute(
        "INSERT INTO ship_lines(order_date, biz_date, wave_no, wms_no, line_no, group_no, "
        "warehouse_code, part_code, qty, amount, status, pick_person, pick_time, wave_person) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (D, D, wave, "SO-%s-%s" % (wh_code, group), "1", group, wh_code, "P1", 1, 100.0,
         "已出库", person if pick_time else "", pick_time or "", person),
    )


def main():
    tmp = tempfile.mkdtemp(prefix="wh_isolation_fix_")
    saved = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        # 两个分公司各一个仓
        cur = conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES('广州分公司','GZ',?,?)",
            (D, D),
        )
        gz_bid = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES('四川分公司','SC',?,?)",
            (D, D),
        )
        sc_bid = cur.lastrowid
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (gz_bid,))
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE16'", (sc_bid,))
        sc_uid = auth.create_user(conn, "sc_user", "四川用户", "Sc@pass123", role="viewer", must_change=0)
        conn.execute("UPDATE users SET branch_id=? WHERE id=?", (sc_bid, sc_uid))
        sc_user = auth.get_user(conn, sc_uid)
        hq_uid = auth.create_user(conn, "hq_user", "总部用户", "Hq@pass123", role="admin", must_change=0)

        # 两仓各自波次/订单组/覆盖/人工记录
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_at) VALUES(?,?,?,?)",
            (D, "W-GZ", "WMWHSE1", db.now_str()),
        )
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_at) VALUES(?,?,?,?)",
            (D, "W-SC", "WMWHSE16", db.now_str()),
        )
        conn.execute(
            "INSERT INTO order_overrides(biz_date, warehouse_code, group_no, route_override, include_flag) "
            "VALUES(?,?,?,?,1)",
            (D, "WMWHSE1", "G-GZ", "广州线路"),
        )
        conn.execute(
            "INSERT INTO order_overrides(biz_date, warehouse_code, group_no, route_override, include_flag) "
            "VALUES(?,?,?,?,1)",
            (D, "WMWHSE16", "G-SC", "四川线路"),
        )
        conn.execute(
            "INSERT INTO wave_candidate_notes(warehouse_code, wave_no, note) VALUES(?,?,?)",
            ("WMWHSE1", "W-GZ", "广东备注"),
        )
        conn.execute(
            "INSERT INTO wave_candidate_notes(warehouse_code, wave_no, note) VALUES(?,?,?)",
            ("WMWHSE16", "W-SC", "四川备注"),
        )
        _insert_line(conn, "WMWHSE1", "W-GZ", "G-GZ")
        _insert_line(conn, "WMWHSE16", "W-SC", "G-SC")
        # 人效数据：广东 1 行、四川 2 行
        conn.execute("INSERT INTO labor_group_members(person, group_key) VALUES('张三','pick')")
        _insert_line(conn, "WMWHSE1", "W-GZ", "G-L1", pick_time=D + " 09:00:00")
        _insert_line(conn, "WMWHSE16", "W-SC", "G-L2", pick_time=D + " 09:00:00")
        _insert_line(conn, "WMWHSE16", "W-SC", "G-L3", pick_time=D + " 09:10:00")
        # 电池确认：两仓同键
        for code in ("WMWHSE1", "WMWHSE16"):
            conn.execute(
                "INSERT INTO battery_confirmations(order_date, reg_date, group_no, part_code, "
                "warehouse_code, confirmed_by, confirmed_at) VALUES(?,?,?,?,?,?,?)",
                (D, D, "G-SC", "P1", code, 1, db.now_str()),
            )
        conn.commit()

        # 1) 四川账号 TEMP VIEW 只看到本仓波次/覆盖/候选备注
        wh.install_session_scope(conn, sc_user, tables=wh.READ_SCOPE_TABLES)
        waves = [r["wave_no"] for r in conn.execute("SELECT wave_no FROM wave_registry")]
        assert waves == ["W-SC"], waves
        assert rules.registered_waves(conn, D) == ["W-SC"]
        overrides = [r["group_no"] for r in conn.execute("SELECT group_no FROM order_overrides")]
        assert overrides == ["G-SC"], overrides
        notes = [r["wave_no"] for r in conn.execute("SELECT wave_no FROM wave_candidate_notes")]
        assert notes == ["W-SC"], notes
        data = rules.order_groups(conn, D, sc_uid, True, included="all", page=1, size=100)
        groups = {r["group_no"] for r in data["rows"]}
        assert "G-GZ" not in groups and "G-SC" in groups, groups
        gsc = next(r for r in data["rows"] if r["group_no"] == "G-SC")
        assert gsc["route"] == "四川线路", gsc["route"]

        # 2) 同一账号切仓后 labor_stats 缓存不串仓（广东 1 行 / 四川 2 行）
        wh.install_session_scope(conn, {"id": hq_uid, "selected_warehouse": "WMWHSE1"}, tables=wh.READ_SCOPE_TABLES)
        gz_stats = rules.labor_stats(conn, D, hq_uid, include_all=False)
        gz_pick = sum(int(r.get("pick_rows") or 0) for r in gz_stats["rows"])
        assert gz_pick == 1, gz_stats["rows"]
        wh.install_session_scope(conn, {"id": hq_uid, "selected_warehouse": "WMWHSE16"}, tables=wh.READ_SCOPE_TABLES)
        sc_stats = rules.labor_stats(conn, D, hq_uid, include_all=False)
        sc_pick = sum(int(r.get("pick_rows") or 0) for r in sc_stats["rows"])
        assert sc_pick == 2, sc_stats["rows"]

        # 3) 电池取消确认按可见仓限定，不误删别仓
        wh.clear_session_scope(conn, wh.READ_SCOPE_TABLES)
        res = battery.unconfirm(
            conn, [{"order_date": D, "group_no": "G-SC", "part_code": "P1"}],
            warehouse_codes=["WMWHSE16"],
        )
        assert res["removed"] == 1, res
        left = [r["warehouse_code"] for r in conn.execute(
            "SELECT warehouse_code FROM battery_confirmations WHERE order_date=? AND group_no=?",
            (D, "G-SC"),
        )]
        assert left == ["WMWHSE1"], left

        # 4) 计划模块权限：普通预设不再默认含 page.plan/action.plan.*，且无全局计划权限
        for role in ("viewer", "editor", "branch_admin"):
            preset = perms.PRESETS[role]
            assert "page.plan" not in preset, role
            assert "scope.plan.global" not in preset, role
            assert not any(p.startswith("action.plan.") for p in preset), role
        assert "scope.plan.global" in perms.PRESETS["admin"]

        print("test_warehouse_isolation_fixes: all checks passed")
    finally:
        if conn is not None:
            try:
                wh.clear_session_scope(conn, wh.READ_SCOPE_TABLES)
            except Exception:
                pass
            conn.close()
        db.DB_PATH, db.DATA_DIR, db._local.conn = saved
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
