# -*- coding: utf-8 -*-
"""M3 按仓库切换（请求头 X-Warehouse-Code）的离线测试。

覆盖：
- 选择器只能在本账号本来可见的启用仓里收窄（越权/停用/不存在→空集）；总部选择后也收窄。
- TEMP VIEW 在总部选择单仓 / 普通账号选择单仓时只返回该仓行；清除后恢复。
- /api/meta 的缓存范围键、ship_applied_at 取仓级值、warehouses 选项仍给全部可见仓。
- data_versions 按仓递增（global meta 仍递增，旧缓存不串）。
"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api import core_mixin  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class FakeMeta(core_mixin.CoreMixin):
    def __init__(self, conn, user, perms):
        self.conn = conn
        self.user = user
        self.perms = set(perms)
        self.result = None

    def require(self, *codes):
        if not (self.perms & set(codes)):
            raise AssertionError("no permission")

    def json_out(self, obj, status=200, headers=None):
        self.result = obj


def main():
    tmp = tempfile.mkdtemp(prefix="m3_switch_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        admin_id = auth.create_user(conn, "m3sw_admin", "管理员", "Adm1n@pass99", role="admin")
        conn.execute(
            "INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
            (admin_id, "action.users.manage", "allow"),
        )
        gz_uid = auth.create_user(conn, "m3sw_gz", "广州用户", "Gz1@pass99", role="viewer")
        other_uid = auth.create_user(conn, "m3sw_other", "别家用户", "Ot1@pass99", role="viewer")
        admin = auth.get_user(conn, admin_id)
        gz_user = auth.get_user(conn, gz_uid)
        other_user = auth.get_user(conn, other_uid)

        cur = conn.execute("INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES('广州分公司','GZ',?,?)",
                           (db.now_str(), db.now_str()))
        gz_bid = cur.lastrowid
        cur = conn.execute("INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES('华东分公司','HD',?,?)",
                           (db.now_str(), db.now_str()))
        hd_bid = cur.lastrowid
        conn.execute("UPDATE wh_warehouse SET enabled=1")
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code IN ('WMWHSE1','WMWHSE2')", (gz_bid,))
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE3'", (hd_bid,))
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE2'")
        conn.execute("UPDATE users SET branch_id=? WHERE id=?", (gz_bid, gz_uid))
        conn.execute("UPDATE users SET branch_id=? WHERE id=?", (hd_bid, other_uid))

        # ------------------ 可见范围 & 选择收敛 ------------------
        check("普通账号基础可见仓=本分公司启用仓（停用仓不可见）",
              warehouses.effective_warehouse_codes(conn, gz_user) == ["WMWHSE1"],
              str(warehouses.effective_warehouse_codes(conn, gz_user)))
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE2'")
        check("基础可见仓=GZ 两个启用仓",
              warehouses.effective_warehouse_codes(conn, gz_user) == ["WMWHSE1", "WMWHSE2"])
        gz_pick = dict(gz_user, selected_warehouse="WMWHSE2")
        check("普通账号选择本分公司仓→只返回该仓",
              warehouses.effective_warehouse_codes(conn, gz_pick) == ["WMWHSE2"])
        gz_bad = dict(gz_user, selected_warehouse="WMWHSE3")
        check("普通账号选择别家分公司仓→空集（不可越权）",
              warehouses.effective_warehouse_codes(conn, gz_bad) == [])
        hq_pick = dict(admin, selected_warehouse="WMWHSE2")
        check("总部/管理员选择单仓→也只返回该仓",
              warehouses.effective_warehouse_codes(conn, hq_pick) == ["WMWHSE2"])
        hq_bad = dict(admin, selected_warehouse="WMWHSE99")
        check("总部选择不存在仓→空集", warehouses.effective_warehouse_codes(conn, hq_bad) == [])
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE2'")
        check("选择已停用仓→空集", warehouses.effective_warehouse_codes(conn, gz_pick) == [])
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE2'")

        # ------------------ scope_clause ------------------
        check("总部未选仓不加范围", warehouses.scope_clause(conn, admin) == ("", []))
        frag, params = warehouses.scope_clause(conn, hq_pick)
        check("总部选择后 scope_clause 收窄到所选仓",
              frag == " AND warehouse_code IN (?)" and params == ["WMWHSE2"], frag + str(params))
        frag, params = warehouses.scope_clause(conn, gz_bad)
        check("越权选择 scope_clause→AND 1=0", frag == " AND 1=0", frag)
        frag, params = warehouses.scope_clause(conn, gz_user)
        check("普通账号未选仓→本分公司全部启用仓",
              frag == " AND warehouse_code IN (?,?)" and params == ["WMWHSE1", "WMWHSE2"], frag + str(params))

        # ------------------ TEMP VIEW 单仓收窄 ------------------
        for wc, day in (("WMWHSE1", "2026-12-25"), ("WMWHSE2", "2026-12-26"), ("WMWHSE3", "2026-12-27")):
            conn.execute(
                "INSERT INTO ship_lines(order_date,wms_no,line_no,warehouse,warehouse_code,fact_key,"
                "part_code,part_name,qty,amount,status,external_no,external_line_no) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (day, wc + "-SO1", "1", "旧仓名", wc, "f-" + wc, "SKU", "备件", 1, 10.0, "已全部发运", "E-" + wc, "1"),
            )
            conn.execute(
                "INSERT INTO inbound_lines(recv_no,part_code,qty_recv,recv_date,erp_wh,line_key,warehouse_code,fact_key)"
                " VALUES(?,?,?,?,?,?,?,?)",
                ("R-" + wc, "SKU", 1, day, "ERP" + wc, "L" + wc, wc, "fi-" + wc),
            )
        conn.commit()
        warehouses.install_session_scope(conn, hq_pick)
        check("总部选择 WMWHSE2：ship_lines 只见 WMWHSE2",
              [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM ship_lines")] == ["WMWHSE2"])
        check("总部选择 WMWHSE2：inbound_lines 只见 WMWHSE2",
              [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM inbound_lines")] == ["WMWHSE2"])
        res = conn.execute("SELECT MIN(order_date) AS mn, MAX(order_date) AS mx FROM ship_lines").fetchone()
        check("总部选择后 rules.data_range 也只反映所选仓", (res["mn"], res["mx"]) == ("2026-12-26", "2026-12-26"))
        warehouses.install_session_scope(conn, gz_pick)
        check("普通账号选择 WMWHSE2：只见本仓",
              [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM ship_lines")] == ["WMWHSE2"])
        warehouses.install_session_scope(conn, gz_user)
        check("清掉选择后普通账号回到两仓",
              sorted(r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM ship_lines"))
              == ["WMWHSE1", "WMWHSE2"])
        warehouses.install_session_scope(conn, gz_bad)
        check("越权选择安装后视图返回 0 行",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == 0)
        warehouses.install_session_scope(conn, admin)
        check("总部未选仓不受限（3 行）",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == 3)
        warehouses.clear_session_scope(conn)

        # ------------------ data_versions 按仓递增 ------------------
        v0 = {c: db.get_version(conn, db.warehouse_scope(c)) for c in ("WMWHSE1", "WMWHSE2")}
        g0 = db.get_version(conn)
        db.bump_version(conn, ["warehouse:WMWHSE1"])
        conn.commit()
        check("bump 后只有 WMWHSE1 版本 +1",
              db.get_version(conn, db.warehouse_scope("WMWHSE1")) == v0["WMWHSE1"] + 1
              and db.get_version(conn, db.warehouse_scope("WMWHSE2")) == v0["WMWHSE2"])
        check("bump 后全局版本仍 +1（旧缓存键全部失效）", db.get_version(conn) == g0 + 1)
        db.bump_version(conn)
        conn.commit()
        check("无参 bump 只推进 global 行",
              db.get_version(conn, db.warehouse_scope("WMWHSE1")) == v0["WMWHSE1"] + 1
              and db.get_version(conn) == g0 + 2)
        versions = db.warehouse_versions(conn, ["WMWHSE1", "WMWHSE2"])
        check("warehouse_versions 返回分仓版本",
              versions == {"WMWHSE1": v0["WMWHSE1"] + 1, "WMWHSE2": v0["WMWHSE2"]}, str(versions))

        # ------------------ /api/meta 行为 ------------------
        core_mixin._META_CACHE.clear()
        core_mixin._META_DATA_CACHE.clear()
        db.set_meta(conn, "ship_applied_at:WMWHSE1", "2026-12-29 10:00:00")
        db.set_meta(conn, "ship_applied_at:WMWHSE2", "2026-12-29 12:00:00")
        conn.commit()
        warehouses.install_session_scope(conn, gz_user, tables=warehouses.READ_SCOPE_TABLES)
        base_meta = FakeMeta(conn, gz_user, {"page.overview"})
        base_meta.api_meta(None, None)
        base = base_meta.result
        check("meta 给普通账号可见仓选项=本分公司启用仓",
              [w["code"] for w in base.get("warehouses", [])] == ["WMWHSE1", "WMWHSE2"], str(base.get("warehouses")))
        check("meta.versions 含可见仓版本",
              set(base.get("versions", {}).keys()) >= {"WMWHSE1", "WMWHSE2"}, str(base.get("versions")))
        check("普通账号未选仓 data_range 覆盖两仓", base.get("data_range", {}).get("min") == "2026-12-25"
              and base.get("data_range", {}).get("max") == "2026-12-26", str(base.get("data_range")))
        check("普通账号未选仓 outbound_updated_at 取各仓最大落账时间",
              base.get("outbound_updated_at") == "2026-12-29 12:00:00", str(base.get("outbound_updated_at")))

        warehouses.install_session_scope(conn, gz_pick, tables=warehouses.READ_SCOPE_TABLES)
        picked_meta = FakeMeta(conn, gz_pick, {"page.overview"})
        picked_meta.api_meta(None, None)
        picked = picked_meta.result
        check("选仓后 meta.warehouses 仍给全部可见仓（前端可切回/换仓）",
              [w["code"] for w in picked.get("warehouses", [])] == ["WMWHSE1", "WMWHSE2"], str(picked.get("warehouses")))
        check("选仓后 meta.data_range 只反映所选仓",
              (picked.get("data_range", {}).get("min"), picked.get("data_range", {}).get("max"))
              == ("2026-12-26", "2026-12-26"), str(picked.get("data_range")))
        check("选仓后 meta.outbound_updated_at 取所选仓落账时间",
              picked.get("outbound_updated_at") == "2026-12-29 12:00:00", str(picked.get("outbound_updated_at")))
        warehouses.install_session_scope(conn, hq_pick, tables=warehouses.READ_SCOPE_TABLES)
        hq_sel_meta = FakeMeta(conn, hq_pick, {"page.overview", "action.users.manage"})
        hq_sel_meta.api_meta(None, None)
        check("总部选仓后 meta.warehouses 给全部启用仓",
              len(hq_sel_meta.result.get("warehouses", [])) == 16, str(len(hq_sel_meta.result.get("warehouses", []))))
        warehouses.clear_session_scope(conn)

        check("_meta_scope_key 区分单仓与普通范围",
              core_mixin._meta_scope_key(conn, gz_pick, set()) == ("warehouse", "WMWHSE2")
              and core_mixin._meta_scope_key(conn, gz_user, set())[0] == "branch"
              and core_mixin._meta_scope_key(conn, admin, {"action.users.manage"}) == ("hq",))
        check("_ship_applied_at 单仓取仓库键、总部取全局键",
              core_mixin._ship_applied_at(conn, ("warehouse", "WMWHSE2")) == "2026-12-29 12:00:00"
              and core_mixin._ship_applied_at(conn, ("hq",)) == db.get_meta(conn, "ship_applied_at", ""))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(tmp, ignore_errors=True)
    print("失败：%d 项" % len(FAILS) if FAILS else "全部通过。")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
