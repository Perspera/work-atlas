# -*- coding: utf-8 -*-
"""M3 配置 API 与请求级仓库范围 TEMP VIEW 的离线测试。"""
import os
import sys
import tempfile
import shutil

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.runtime import ApiError  # noqa: E402
from api.warehouse_mixin import WarehouseMixin  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class FakeHandler(WarehouseMixin):
    def __init__(self, conn, user, body=None):
        self.conn = conn
        self.user = user
        self.body = body or {}
        self.result = None

    def require(self, *codes):
        if "action.users.manage" not in set(codes):
            raise ApiError(403, "没有权限执行该操作")
        if not auth.is_admin(self.conn, self.user["id"]):
            raise ApiError(403, "没有权限执行该操作")

    def read_json(self):
        return dict(self.body)

    def json_out(self, obj, status=200, headers=None):
        self.result = obj

    def client_ip(self):
        return "127.0.0.1"


def call(conn, user, method, *args, body=None):
    h = FakeHandler(conn, user, body)
    try:
        getattr(WarehouseMixin, method)(h, *args, None)
        return h.result, None
    except ApiError as exc:
        return None, exc


def main():
    tmp = tempfile.mkdtemp(prefix="m3_scope_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        admin_id = auth.create_user(conn, "m3admin", "管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (admin_id, "action.users.manage", "allow"))
        admin = auth.get_user(conn, admin_id)
        uid = auth.create_user(conn, "gzuser", "广州用户", "Gz1@pass99", role="viewer")
        user = auth.get_user(conn, uid)

        # ------------------ 初始种子与配置 API ------------------
        check("seed 16 个仓库", conn.execute("SELECT COUNT(*) AS c FROM wh_warehouse").fetchone()["c"] == 16)
        seed_list = warehouses.list_warehouses(conn)
        check("初始仓库均未分配分公司", all(w["branch_id"] is None for w in seed_list))
        # 普通用户不能调用配置接口
        _, exc = call(conn, user, "api_wh_config", None)
        check("普通用户读配置 403", exc is not None and exc.status == 403)

        res, exc = call(conn, admin, "api_wh_branch_create", None, body={"name": "广州分公司", "code": "GZ"})
        check("创建分公司成功", exc is None and res and res.get("id"))
        gz_bid = res["id"]
        _, exc = call(conn, admin, "api_wh_branch_create", None, body={"name": "广州分公司"})
        check("分公司重名 409", exc is not None and exc.status == 409)

        res, exc = call(conn, admin, "api_wh_warehouse_create", None, body={
            "code": "WMWHSE99", "name": "新测试仓", "schema_name": "wmswh99",
            "ds_id": 5, "branch_id": gz_bid, "default_window_days": {"ship_tracking": 2, "receipt_putaway": 5},
        })
        check("新增仓库成功且默认停用", exc is None and res and res.get("enabled") == 0, str(exc))
        new_id = res["id"]
        new_row = conn.execute("SELECT * FROM wh_warehouse WHERE id=?", (new_id,)).fetchone()
        check("新仓库 branch_id 持久化", new_row["branch_id"] == gz_bid)
        check("新仓库默认窗口持久化", "receipt_putaway" in new_row["default_window_days"])
        _, exc = call(conn, admin, "api_wh_warehouse_create", None, body={
            "code": "WMWHSE99", "name": "重复", "schema_name": "wmswh98", "ds_id": 5})
        check("仓库编码重复 409", exc is not None and exc.status == 409)
        _, exc = call(conn, admin, "api_wh_warehouse_create", None, body={
            "code": "x", "name": "坏编码", "schema_name": "bad-name", "ds_id": 5})
        check("非法编码/schema 拒绝", exc is not None and exc.status == 400)
        _, exc = call(conn, admin, "api_wh_warehouse_delete", type("M", (), {"group": lambda self, i: str(new_id)})())
        check("停用仓有历史不可删（本测试仓无历史可删）", exc is None)

        # 正式种子仓 WMWHSE1/2 绑定分公司并启用
        conn.execute("UPDATE wh_warehouse SET enabled=1")
        w1 = conn.execute("SELECT id FROM wh_warehouse WHERE code='WMWHSE1'").fetchone()["id"]
        w2 = conn.execute("SELECT id FROM wh_warehouse WHERE code='WMWHSE2'").fetchone()["id"]
        res, exc = call(conn, admin, "api_wh_warehouse_update", type("M", (), {"group": lambda self, i: str(w1)})(),
                        body={"branch_id": gz_bid, "enabled": 1})
        check("绑定 WMWHSE1 到广州分公司", exc is None, str(exc))
        _, exc = call(conn, admin, "api_wh_branch_delete", type("M", (), {"group": lambda self, i: str(gz_bid)})(), body=None)
        check("有仓库的分公司不可删", exc is not None and exc.status == 409)

        # 账号归属
        res, exc = call(conn, admin, "api_user_branch", type("M", (), {"group": lambda self, i: str(uid)})(),
                        body={"branch_id": gz_bid})
        check("设置用户所属分公司成功", exc is None and warehouses.get_user_branch_id(conn, uid) == gz_bid)
        user = auth.get_user(conn, uid)
        _, exc = call(conn, admin, "api_user_branch", type("M", (), {"group": lambda self, i: str(uid)})(),
                      body={"branch_id": 99999})
        check("绑定不存在分公司拒绝", exc is not None and exc.status == 400)

        # ------------------ 范围 TEMP VIEW ------------------
        for wc, ext, rn, sku, qty in (
            ("WMWHSE1", "GZ-1", "1", "SKU-GZ", 3), ("WMWHSE2", "LN-1", "1", "SKU-LN", 5),
        ):
            conn.execute(
                "INSERT INTO ship_lines(order_date,wms_no,line_no,warehouse,warehouse_code,fact_key,"
                "part_code,part_name,qty,amount,status,external_no,external_line_no) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("2026-12-25", wc + "-SO1", "1", "旧仓名", wc, "f-" + ext, sku, "备件" + ext, qty, 100.0,
                 "已全部发运", ext, rn),
            )
            conn.execute(
                "INSERT INTO inbound_lines(recv_no,part_code,qty_recv,recv_date,erp_wh,line_key,warehouse_code,fact_key)"
                " VALUES(?,?,?,?,?,?,?,?)",
                ("RCV-" + wc, sku, qty, "2026-12-25", "虚拟仓" + wc, "L-" + ext, wc, "fi-" + ext),
            )
        # WMWHSE1 已启用且已绑广州；WMWHSE2 未绑定但默认启用；普通用户只应看 WMWHSE1
        scope = warehouses.install_session_scope(conn, user)
        check("普通用户范围仅广州启用仓", scope == {"unrestricted": False, "warehouse_codes": ["WMWHSE1"]}, str(scope))
        check("ship_lines 查询自动只返回 WMWHSE1",
              [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM ship_lines")] == ["WMWHSE1"])
        check("inbound_lines 查询自动只返回 WMWHSE1",
              [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM inbound_lines")] == ["WMWHSE1"])
        check("现有规则 data_range 通过视图自动收窄", list(rules.data_range(conn).items())[0][1] in ("2026-12-25", None))
        # 普通用户直接尝试写 ship_lines 被视图阻挡
        try:
            conn.execute("INSERT INTO ship_lines(wms_no,line_no) VALUES('X','1')")
            wrote = True
        except Exception as exc:
            wrote = False
        check("普通用户写 ship_lines 被 TEMP VIEW 拒绝", not wrote)
        # 停用后立即不可见
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE1'")
        scope = warehouses.install_session_scope(conn, user)
        check("停用唯一可见仓后返回 0 行",
              scope["warehouse_codes"] == [] and conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == 0)
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE1'")
        # 管理员/总部不限制
        scope = warehouses.install_session_scope(conn, admin)
        check("管理员不受仓库范围限制",
              scope["unrestricted"] is True and conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == 2)
        check("管理员可见全部入库行",
              conn.execute("SELECT COUNT(*) AS c FROM inbound_lines").fetchone()["c"] == 2)
        warehouses.install_session_scope(conn, user)
        # 有历史数据的仓不能改 schema/ds_id
        _, exc = call(conn, admin, "api_wh_warehouse_update", type("M", (), {"group": lambda self, i: str(w1)})(),
                      body={"schema_name": "wmswh9"})
        check("已有历史数据禁止改 schema", exc is not None and exc.status == 409)
        # 清理视图后普通连接恢复可见全部（证明视图是会话级）
        warehouses.clear_session_scope(conn)
        check("清除视图后恢复全量读取", conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == 2)
        # 回归：连接被 keepalive 复用时，清掉视图后落账 UPDATE main 表必须成功，
        # 不能报 cannot modify ship_lines because it is a view。
        try:
            conn.execute("UPDATE ship_lines SET qty=qty WHERE warehouse_code='WMWHSE1'")
            updated = True
        except Exception:
            updated = False
        check("清除视图后可直接 UPDATE ship_lines", updated)
        # 回归：先挂只读全量视图、再切到写请求的 SCOPE_TABLES，归档表视图也必须被清掉
        warehouses.install_session_scope(conn, user, tables=warehouses.READ_SCOPE_TABLES)
        warehouses.install_session_scope(conn, user, tables=warehouses.SCOPE_TABLES)
        temp_views = {r[0] for r in conn.execute("SELECT name FROM sqlite_temp_master WHERE type='view'")}
        check("切换范围表集合后不残留归档表 TEMP VIEW",
              temp_views <= set(warehouses.SCOPE_TABLES), str(sorted(temp_views)))
        warehouses.clear_session_scope(conn)

        # ------------------ /api/wh/config 目录 ------------------
        res, exc = call(conn, admin, "api_wh_config", None)
        check("配置接口返回分支/仓库/账号/查询目录",
              exc is None and res and len(res["warehouses"]) >= 16 and res["queries"] and "error" not in res["queries"][0])
        check("配置接口标记总部不限",
              res["scope"]["is_hq"] is True
              and any(q.get("code") == "receipt_putaway" for q in res["queries"]))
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
