# -*- coding: utf-8 -*-
"""组件缓存按仓库范围共享：_widget_calc 传入范围指纹，archive 保持按账号隔离。"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.dashboard_mixin import DashboardMixin  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402
from backend.domain import widgets  # noqa: E402


class FakeApi(DashboardMixin):
    def __init__(self, conn, user):
        self.conn = conn
        self.user = user

    def require(self, *perms):
        return None

    def form_amount_guard(self, spec):
        return spec

    def with_amount(self):
        return True


def test_widget_calc_passes_scope():
    tmp = tempfile.mkdtemp(prefix="wa_widget_scope_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    orig_run = widgets.run
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        now = "2026-12-30 09:00:00"
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("广州", "GZ", "", now, now))
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("武汉", "WH", "", now, now))
        gz = conn.execute("SELECT id FROM wh_branch WHERE code='GZ'").fetchone()["id"]
        wh = conn.execute("SELECT id FROM wh_branch WHERE code='WH'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET enabled=1, branch_id=? WHERE code='WMWHSE1'", (gz,))
        conn.execute("UPDATE wh_warehouse SET enabled=1, branch_id=? WHERE code='WMWHSE2'", (wh,))
        admin_id = auth.create_user(conn, "ws_admin", "管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (admin_id, "action.users.manage", "allow"))
        gz_id = auth.create_user(conn, "ws_gz", "广州用户", "Gz1@pass99", role="viewer")
        gz2_id = auth.create_user(conn, "ws_gz2", "广州用户二", "Gz2@pass99", role="viewer")
        wh_id = auth.create_user(conn, "ws_wh", "武汉用户", "Wh1@pass99", role="viewer")
        warehouses.set_user_branch(conn, gz_id, gz)
        warehouses.set_user_branch(conn, gz2_id, gz)
        warehouses.set_user_branch(conn, wh_id, wh)
        admin = auth.get_user(conn, admin_id)
        gz_user = auth.get_user(conn, gz_id)
        gz2_user = auth.get_user(conn, gz2_id)
        wh_user = auth.get_user(conn, wh_id)
        calls = []

        def fake_run(conn, biz_date, user_id, spec, with_amount=True, archive=False,
                     context=None, scope=None):
            calls.append({"user": user_id, "scope": scope, "archive": archive})
            return {"kind": "series"}

        widgets.run = fake_run
        body = {"widget_type": "bar", "date": "2026-12-30", "spec": {"dataset": "trend"}}
        FakeApi(conn, gz_user)._widget_calc(dict(body))
        FakeApi(conn, gz2_user)._widget_calc(dict(body))  # 同仓另一账号
        FakeApi(conn, wh_user)._widget_calc(dict(body))
        FakeApi(conn, admin)._widget_calc(dict(body))
        selected = dict(gz_user)
        selected["selected_warehouse"] = "WMWHSE1"
        FakeApi(conn, selected)._widget_calc(dict(body))
        FakeApi(conn, gz_user)._widget_calc(dict(body, mode="archive"))
        scopes = [c["scope"] for c in calls]
        assert scopes == [
            "codes:WMWHSE1", "codes:WMWHSE1", "codes:WMWHSE2", "all", "codes:WMWHSE1", None,
        ], scopes
        assert calls[-1]["archive"] is True, calls[-1]
        # 两个广州账号 user_id 不同，但传给 widgets 的范围指纹一致，缓存键因此相同。
        assert calls[0]["user"] == gz_id and calls[1]["user"] == gz2_id
    finally:
        widgets.run = orig_run
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(tmp, ignore_errors=True)


def test_run_cache_key_uses_scope():
    widgets._CACHE.clear()
    widgets._INFLIGHT.clear()
    calls = []
    orig = widgets._run_uncached

    def fake(conn, biz_date, user_id, spec, with_amount=True, archive=False, context=None):
        calls.append(user_id)
        return {"kind": "series"}

    widgets._run_uncached = fake
    try:
        spec = {"dataset": "trend"}
        widgets.run(None, "2026-12-30", 10, spec, scope="codes:WMWHSE1")
        widgets.run(None, "2026-12-30", 11, spec, scope="codes:WMWHSE1")
        widgets.run(None, "2026-12-30", 10, spec, scope="codes:WMWHSE2")
        widgets.run(None, "2026-12-30", 10, spec)
        widgets.run(None, "2026-12-30", 11, spec)
        assert calls == [10, 10, 10, 11], calls
    finally:
        widgets._run_uncached = orig
        widgets._CACHE.clear()
        widgets._INFLIGHT.clear()


if __name__ == "__main__":
    test_widget_calc_passes_scope()
    test_run_cache_key_uses_scope()
    print("test_widget_scope_cache: passed")
