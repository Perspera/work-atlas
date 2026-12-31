# -*- coding: utf-8 -*-
"""方案 A：分公司管理员权限解耦、防越权/防提权与 13 仓批量建号测试。

用法：
    python tools/tests/test_branch_admin_scope.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import admin_mixin, core_mixin, inbound_mixin, warehouse_mixin  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from backend.core import auth, db, perms  # noqa: E402
from backend.core import warehouses as wh  # noqa: E402
from tools.create_branch_admins import BRANCH_ADMIN_SPECS, provision_branch_admins  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _fresh_db():
    tmp = tempfile.mkdtemp(prefix="branch_admin_test_")
    db.DB_PATH = os.path.join(tmp, "dashboard.db")
    conn = db.init_db()
    now = db.now_str()
    conn.execute("DELETE FROM wh_warehouse")
    conn.execute("DELETE FROM wh_branch")
    conn.execute("INSERT INTO wh_branch(id, code, name, created_at, updated_at) VALUES(1,'BR-GZ','广州分公司',?,?)", (now, now))
    conn.execute("INSERT INTO wh_warehouse(code, name, schema_name, ds_id, branch_id, enabled, priority, created_at, updated_at) VALUES('WMWHSE1','广州仓','WMWHSE1',5,1,1,1,?,?)", (now, now))
    for idx, (bcode, wh_code, _uname, _dname) in enumerate(BRANCH_ADMIN_SPECS, start=5):
        conn.execute(
            "INSERT INTO wh_branch(id, code, name, created_at, updated_at) VALUES(?,?,?,?,?)",
            (idx, bcode, f"测试{bcode}", now, now),
        )
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, ds_id, branch_id, enabled, priority, created_at, updated_at) VALUES(?,?,?,5,?,1,?,?,?)",
            (wh_code, f"仓{wh_code}", wh_code, idx, idx, now, now),
        )
    conn.commit()
    return conn


class _FakeHandler(admin_mixin.AdminMixin, warehouse_mixin.WarehouseMixin, inbound_mixin.InboundMixin):
    def __init__(self, conn, uid, body=None):
        self.conn = conn
        self.user = dict(auth.get_user(conn, uid))
        self.perms = auth.effective_permissions(conn, uid)
        self._body = body or {}
        self.out = None

    def require(self, *codes):
        if not auth.require(self.perms, *codes):
            raise ApiError(403, "无权限")

    def read_json(self):
        return self._body

    def client_ip(self):
        return "127.0.0.1"

    def json_out(self, payload, status=200):
        self.out = (status, payload)


def _expect_403(fn):
    try:
        fn()
    except ApiError as exc:
        return exc.status == 403, exc.message
    return False, "未抛出 ApiError"


def main():
    conn = _fresh_db()

    hq_id = auth.create_user(conn, "hq_admin", "总部管理员", "Admin1234", role="admin", must_change=0)
    wh.set_user_branch(conn, hq_id, 1)
    check("总部管理员 is_hq_user=True", wh.is_hq_user(conn, hq_id))
    check("总部管理员可见全部 14 仓", len(wh.effective_warehouse_codes(conn, dict(auth.get_user(conn, hq_id)))) == 14)

    # 1. 批量创建 13 个分公司管理员（dry-run -> apply -> 幂等重跑）
    dry = provision_branch_admins(conn, apply=False)
    check("dry-run 计划创建 13 个账号", len(dry["planned"]) == 13 and len(dry["created"]) == 0)

    res = provision_branch_admins(conn, apply=True)
    check("apply 成功创建 13 个账号", len(res["created"]) == 13)
    check("13 个账号全部通过单仓范围校验", len(res["verified"]) == 13 and all(v["ok"] for v in res["verified"]))

    rerun = provision_branch_admins(conn, apply=True)
    check("重复执行幂等跳过全部 13 个账号", len(rerun["created"]) == 0 and len(rerun["skipped"]) == 13)

    ln_user = auth.get_user_by_username(conn, "admin_ln")
    js_user = auth.get_user_by_username(conn, "admin_js")
    ln_id, js_id = ln_user["id"], js_user["id"]

    check("admin_ln 持有 action.users.manage", "action.users.manage" in auth.effective_permissions(conn, ln_id))
    check("admin_ln is_hq_user=False", not wh.is_hq_user(conn, ln_id))
    check("admin_ln 仅可见 WMWHSE2", wh.effective_warehouse_codes(conn, dict(ln_user)) == ["WMWHSE2"])
    check(
        "admin_ln meta 缓存作用域为 branch 而非 hq",
        core_mixin._meta_scope_key(conn, dict(ln_user), auth.effective_permissions(conn, ln_id)) == ("branch", ("WMWHSE2",)),
    )

    # 2. 即使把 admin_ln 加入含 scope.all_warehouses 的组，拒绝优先仍生效
    conn.execute("INSERT INTO groups(id, name) VALUES(99, '总部组')")
    conn.execute("INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(99, 'scope.all_warehouses', 'allow')")
    conn.execute("INSERT INTO group_members(group_id, user_id) VALUES(99, ?)", (ln_id,))
    check("加入总部组后拒绝优先仍保持非总部", not wh.is_hq_user(conn, ln_id))
    conn.execute("DELETE FROM group_members WHERE group_id=99 AND user_id=?", (ln_id,))

    # 3. 越权与提权防护
    h_ln = _FakeHandler(conn, ln_id)
    h_ln.api_users(None, {})
    listed_names = [u["username"] for u in h_ln.out[1]["rows"]]
    check("admin_ln 用户列表仅见本分公司账号", listed_names == ["admin_ln"], listed_names)

    # 允许创建本分公司普通员工
    h_create_ok = _FakeHandler(conn, ln_id, {"username": "ln_staff1", "password": "User1234", "role": "viewer"})
    h_create_ok.api_user_create(None, {})
    staff = auth.get_user_by_username(conn, "ln_staff1")
    check("admin_ln 成功创建本分公司员工并自动绑定 branch_id", staff is not None and staff["branch_id"] == ln_user["branch_id"])

    # 禁止跨分公司创建
    ok, msg = _expect_403(
        lambda: _FakeHandler(
            conn, ln_id, {"username": "js_hack", "password": "User1234", "role": "viewer", "branch_id": js_user["branch_id"]}
        ).api_user_create(None, {})
    )
    check("禁止跨分公司创建账号", ok, msg)

    # 禁止创建总部角色 / 授予 scope.all_warehouses / 加入含总部权限的组
    ok, msg = _expect_403(
        lambda: _FakeHandler(conn, ln_id, {"username": "hq_hack", "password": "User1234", "role": "admin"}).api_user_create(None, {})
    )
    check("禁止创建总部 admin 角色", ok, msg)

    ok, msg = _expect_403(
        lambda: _FakeHandler(
            conn, ln_id, {"username": "esc_hack", "password": "User1234", "role": "viewer", "allow": ["scope.all_warehouses"]}
        ).api_user_create(None, {})
    )
    check("禁止直接授予 scope.all_warehouses", ok, msg)

    ok, msg = _expect_403(
        lambda: _FakeHandler(
            conn, ln_id, {"username": "grp_hack", "password": "User1234", "role": "viewer", "groups": [99]}
        ).api_user_create(None, {})
    )
    check("禁止将账号加入含总部视野的用户组", ok, msg)

    # 禁止修改/重置其他分公司或总部账号
    class _Match:
        def __init__(self, val):
            self._val = str(val)
        def group(self, _n):
            return self._val

    ok, msg = _expect_403(
        lambda: _FakeHandler(conn, ln_id, {"display_name": "篡改"}).api_user_update(_Match(js_id), {})
    )
    check("禁止修改其他分公司账号", ok, msg)

    ok, msg = _expect_403(
        lambda: _FakeHandler(conn, ln_id, {"password": "NewPwd123"}).api_user_reset(_Match(hq_id), {})
    )
    check("禁止重置总部账号密码", ok, msg)

    # 禁止访问组织/仓库全局管理接口
    ok, msg = _expect_403(lambda: _FakeHandler(conn, ln_id)._wh_require_admin())
    check("禁止访问全局组织/仓库/DM调度接口", ok, msg)

    # 禁止配置他仓入库预警阈值，允许配置本仓
    ok, msg = _expect_403(lambda: _FakeHandler(conn, ln_id)._inbound_alert_warehouse({"warehouse_code": "WMWHSE3"}))
    check("禁止配置他仓入库预警阈值", ok, msg)
    code, _wh = _FakeHandler(conn, ln_id)._inbound_alert_warehouse({"warehouse_code": "WMWHSE2"})
    check("允许配置本仓入库预警阈值", code == "WMWHSE2")

    # 4. 一次性迁移不把已创建的 branch_admin 升级为总部
    db._migrate(conn)
    check("重复运行 db._migrate 不误升权 branch_admin", not wh.is_hq_user(conn, ln_id))

    conn.close()
    if FAILS:
        print(f"\n失败 {len(FAILS)} 项：{FAILS}")
        sys.exit(1)
    print("\n全部通过。")


if __name__ == "__main__":
    main()
