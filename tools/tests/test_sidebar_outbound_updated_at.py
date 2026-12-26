# -*- coding: utf-8 -*-
"""侧栏「出库数据更新」时间：取发运账本最新落账时间，按仓库范围，空则回退旧归档。"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.core_mixin import CoreMixin, _META_CACHE, _META_DATA_CACHE  # noqa: E402
from backend.archives import outbound_ship  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print("OK   " + name)
    else:
        FAILED += 1
        print("FAIL " + name + ((" :: " + str(detail)) if detail else ""))


class MetaFake(CoreMixin):
    def __init__(self, conn, user):
        self.conn = conn
        self.user = user
        self.perms = set()
        self.result = None

    def require(self, *codes):
        return None

    def json_out(self, obj, status=200, headers=None):
        self.result = obj


def meta(conn, user):
    # 测试里直接改库（不推 data_version），两层缓存都要清掉再取。
    _META_CACHE.clear()
    _META_DATA_CACHE.clear()
    handle = MetaFake(conn, user)
    CoreMixin.api_meta(handle, None, {})
    return handle.result or {}


def main():
    global PASSED, FAILED
    tmp = tempfile.mkdtemp(prefix="sidebar_updated_at_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        legacy = "2026-12-25 21:02:36"
        conn.execute("INSERT INTO outbound_archive(id, updated_at) VALUES(1, ?)", (legacy,))

        admin_id = auth.create_user(conn, "sb_admin", "管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (admin_id, "action.users.manage", "allow"))
        admin = auth.get_user(conn, admin_id)

        now = "2026-12-26 09:00:00"
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("广州分公司", "GZ", "", now, now))
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("其他分公司", "OTHER", "", now, now))
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("无仓分公司", "NONE", "", now, now))
        gz_bid = conn.execute("SELECT id FROM wh_branch WHERE code='GZ'").fetchone()["id"]
        other_bid = conn.execute("SELECT id FROM wh_branch WHERE code='OTHER'").fetchone()["id"]
        none_bid = conn.execute("SELECT id FROM wh_branch WHERE code='NONE'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (gz_bid,))
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE2'", (other_bid,))
        gz_uid = auth.create_user(conn, "sb_gz", "广州用户", "Gz1@pass99", role="viewer")
        other_uid = auth.create_user(conn, "sb_other", "其他用户", "Ot1@pass99", role="viewer")
        warehouses.set_user_branch(conn, gz_uid, gz_bid)
        warehouses.set_user_branch(conn, other_uid, none_bid)
        gz = auth.get_user(conn, gz_uid)
        other = auth.get_user(conn, other_uid)

        # 还没有发运账本数据时保留旧归档时间，不显示空值。
        warehouses.install_session_scope(conn, admin)
        check("无发运数据时 latest_updated 为空", outbound_ship.latest_updated(conn) == "")
        check("无发运数据时回退旧归档时间", meta(conn, admin).get("outbound_updated_at") == legacy,
              meta(conn, admin).get("outbound_updated_at"))

        # 两个仓库写入不同更新时间：管理员取全局最大，广州用户只看自己仓库。
        conn.execute(
            "INSERT INTO ship_lines(order_date, wms_no, line_no, warehouse_code, updated_at) "
            "VALUES(?,?,?,?,?)", ("2026-12-24 09:00:00", "SB-GZ-1", "1", "WMWHSE1", "2026-12-26 11:21:04"))
        conn.execute(
            "INSERT INTO ship_lines(order_date, wms_no, line_no, warehouse_code, updated_at) "
            "VALUES(?,?,?,?,?)", ("2026-12-25 09:00:00", "SB-OTHER-1", "1", "WMWHSE2", "2026-12-26 11:30:00"))

        warehouses.install_session_scope(conn, admin)
        admin_meta = meta(conn, admin)
        check("管理员显示最新发运落账时间而非旧归档",
              admin_meta.get("outbound_updated_at") == "2026-12-26 11:30:00",
              admin_meta.get("outbound_updated_at"))

        warehouses.install_session_scope(conn, gz)
        gz_meta = meta(conn, gz)
        check("普通用户只显示本仓最新发运落账时间",
              gz_meta.get("outbound_updated_at") == "2026-12-26 11:21:04",
              gz_meta.get("outbound_updated_at"))

        # 本仓没有发运数据时回退旧归档，且不会泄漏别的仓库的发运时间。
        warehouses.install_session_scope(conn, other)
        other_meta = meta(conn, other)
        check("无可见发运数据时回退旧归档且不泄漏他仓时间",
              other_meta.get("outbound_updated_at") == legacy, other_meta.get("outbound_updated_at"))

        # 后续同步更新发运行后，侧栏时间随之前进到新的 updated_at。
        warehouses.clear_session_scope(conn, warehouses.READ_SCOPE_TABLES)
        conn.execute("UPDATE ship_lines SET updated_at=? WHERE warehouse_code='WMWHSE1'",
                     ("2026-12-26 11:36:18",))
        warehouses.install_session_scope(conn, admin)
        moved = meta(conn, admin)
        check("再次落账后侧栏时间更新为最新 updated_at",
              moved.get("outbound_updated_at") == "2026-12-26 11:36:18", moved.get("outbound_updated_at"))
    finally:
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db._local.conn = old[2]
        _META_CACHE.clear()
        _META_DATA_CACHE.clear()
        shutil.rmtree(tmp, ignore_errors=True)

    print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
