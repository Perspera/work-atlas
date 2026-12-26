# -*- coding: utf-8 -*-
"""DM 定时同步：服务端配置、运行配置接口与仓库引用保护。"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.admin_mixin import AdminMixin  # noqa: E402
from api.dm_sync_mixin import DmSyncMixin  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from api.warehouse_mixin import WarehouseMixin  # noqa: E402
from backend.core import auth, db, warehouses as wh  # noqa: E402
from backend.dm_sync import scheduler_config as sc  # noqa: E402
from backend.dm_sync import token as dm_token  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))


class FakeHandler(WarehouseMixin, DmSyncMixin, AdminMixin):
    def __init__(self, conn, user, body=None, headers=None):
        self.conn = conn
        self.user = user
        self.body = body if body is not None else {}
        self.headers = headers or {}
        self.path = "/api/dm-sync/scheduler-runtime"
        self.result = None
        self.status = 200

    def require(self, *codes):
        if "action.users.manage" not in codes or not auth.is_admin(self.conn, self.user["id"]):
            raise ApiError(403, "没有权限执行该操作")

    def read_json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body

    def json_out(self, obj, status=200, headers=None):
        self.result = obj
        self.status = status

    def client_ip(self):
        return "127.0.0.1"


def call(conn, user, method, *args, body=None, headers=None):
    h = FakeHandler(conn, user, body, headers)
    try:
        if method == "handle_dm_sync_scheduler_runtime":
            h.handle_dm_sync_scheduler_runtime()
        else:
            getattr(h, method)(None, None)
        return h.result, None, h
    except ApiError as exc:
        return None, exc, h


def base_config(**overrides):
    cfg = {
        "version": 1, "enabled": True, "warehouse": "WMWHSE1",
        "active_start": "08:05", "active_end": "20:05",
        "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
        "workers": 2, "schedule_utc_offset": "+09:00",
    }
    cfg.update(overrides)
    return cfg


def main():
    tmp = tempfile.mkdtemp(prefix="dm_remote_scheduler_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        admin_id = auth.create_user(conn, "schedadmin", "调度管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (admin_id, "action.users.manage", "allow"))
        admin = auth.get_user(conn, admin_id)
        viewer_id = auth.create_user(conn, "schedviewer", "普通用户", "View1@pass99", role="viewer")
        viewer = auth.get_user(conn, viewer_id)

        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code IN ('WMWHSE1','WMWHSE2')")
        w1 = conn.execute("SELECT * FROM wh_warehouse WHERE code='WMWHSE1'").fetchone()
        w2 = conn.execute("SELECT * FROM wh_warehouse WHERE code='WMWHSE2'").fetchone()

        print("== 初始配置与查询目录 ==")
        initial = sc.get_config(conn)
        check("未配置返回 configured=False/revision=0/config=None",
              initial["configured"] is False and initial["revision"] == 0 and initial["config"] is None, initial)
        cfg_res, exc, _ = call(conn, admin, "api_wh_config")
        check("仓库页配置接口包含 dm_scheduler 与查询目录",
              exc is None and cfg_res["dm_scheduler"]["configured"] is False and
              any(q.get("code") == "ship_tracking" for q in cfg_res["queries"]), cfg_res)
        check("查询目录统一输出 max_window_days/window_days",
              all("max_window_days" in q and "window_days" in q for q in cfg_res["queries"] if "code" in q))
        _, exc, _ = call(conn, viewer, "api_dm_sync_scheduler_config_save",
                         body={"revision": 0, "config": base_config()})
        check("非管理员保存配置 403", exc is not None and exc.status == 403, exc and exc.message)

        tok = dm_token.rotate(conn)["token"]
        _, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime")
        check("runtime 未持令牌 401", exc is not None and exc.status == 401, exc and exc.message)
        _, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime", headers={"X-DM-Token": "x" * 40})
        check("runtime 错误令牌 401", exc is not None and exc.status == 401, exc and exc.message)
        _, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime", headers={"X-DM-Token": tok})
        check("runtime 未配置返回 409", exc is not None and exc.status == 409 and "尚未配置" in exc.message,
              exc and exc.message)

        print("== 保存校验、版本与审计 ==")
        _, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save", body={"revision": 0, "config": base_config(), "x": 1})
        check("顶层未知字段 400", exc is not None and exc.status == 400, exc and exc.message)
        _, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                         body={"revision": 0, "config": base_config(workers=5)})
        check("非法 workers 400", exc is not None and exc.status == 400, exc and exc.message)
        _, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                         body={"revision": 0, "config": base_config(warehouse="WMWHSE99")})
        check("不存在仓库 400", exc is not None and exc.status == 400, exc and exc.message)
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE2'")
        _, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                         body={"revision": 0, "config": base_config(warehouse="WMWHSE2")})
        check("停用仓库不能选中 400", exc is not None and exc.status == 400 and "停用" in exc.message,
              exc and exc.message)
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE2'")

        saved, exc, h = call(conn, admin, "api_dm_sync_scheduler_config_save",
                             body={"revision": 0, "config": base_config()})
        check("管理员首次保存成功 revision=1/updated_by 为显示名",
              exc is None and saved["ok"] and saved["scheduler"]["revision"] == 1 and
              saved["scheduler"]["updated_by"] == "调度管理员" and saved["scheduler"]["configured"] is True,
              exc and exc.message or saved)
        audit = conn.execute("SELECT * FROM audit_log WHERE action='dm_sync.scheduler.update' ORDER BY id DESC LIMIT 1").fetchone()
        check("保存写入审计", audit is not None and "WMWHSE1" in audit["detail"] and audit["user_id"] == admin_id)
        _, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                         body={"revision": 0, "config": base_config(workers=3)})
        check("旧 revision 保存 409", exc is not None and exc.status == 409 and "刷新" in exc.message,
              exc and exc.message)
        saved2, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                              body={"revision": 1, "config": base_config(workers=3, enabled=False)})
        check("最新 revision 保存为 revision=2", exc is None and saved2["scheduler"]["revision"] == 2, exc and exc.message)
        check("停用但保留仓库引用", sc.references_warehouse(conn, "WMWHSE1") is True)
        saved3, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                              body={"revision": 2, "config": base_config(workers=1, enabled=True)})
        check("重新启用为 revision=3", exc is None and saved3["scheduler"]["revision"] == 3, exc and exc.message)

        print("== 机器运行配置 ==")
        runtime, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime", headers={"X-DM-Token": tok})
        check("机器令牌读取运行配置成功",
              exc is None and runtime["revision"] == 3 and runtime["config"]["workers"] == 1 and
              runtime["warehouse"]["code"] == "WMWHSE1" and runtime["warehouse"]["schema"] == w1["schema_name"] and
              runtime["warehouse"]["ds_id"] == w1["ds_id"], exc and exc.message or runtime)
        check("runtime 不携带 cloud_base_url", "cloud_base_url" not in runtime["config"])
        check("runtime 包含 updated_at 与 updated_by",
              isinstance(runtime["updated_at"], str) and runtime["updated_by"] == "调度管理员", runtime)
        db.set_meta(conn, dm_token.META_LAST_USED, "stale")

        print("== 仓库引用保护 ==")
        # 通过伪造 match 调真实更新处理
        h = FakeHandler(conn, admin, {"enabled": 0})
        try:
            h.api_wh_warehouse_update(type("M", (), {"group": lambda self, i: str(w1["id"])})(), None)
            blocked = None
        except ApiError as err:
            blocked = err
        check("被引用仓库禁止停用 409", blocked is not None and blocked.status == 409 and "DM 定时同步" in blocked.message,
              blocked and blocked.message)
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE1'")
        h = FakeHandler(conn, admin, {})
        try:
            h.api_wh_warehouse_delete(type("M", (), {"group": lambda self, i: str(w1["id"])})(), None)
            blocked = None
        except ApiError as err:
            blocked = err
        check("被引用仓库禁止删除 409", blocked is not None and blocked.status == 409 and "DM 定时同步" in blocked.message,
              blocked and blocked.message)
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE1'")
        # 即使调度停用，只要引用未换仍保护
        _, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                         body={"revision": 3, "config": base_config(enabled=False)})
        check("停用调度后引用仍在", exc is None and sc.references_warehouse(conn, "WMWHSE1") is True)
        h = FakeHandler(conn, admin, {"enabled": 0})
        try:
            h.api_wh_warehouse_update(type("M", (), {"group": lambda self, i: str(w1["id"])})(), None)
            blocked = None
        except ApiError as err:
            blocked = err
        check("调度停用但引用残留时仍禁止停用仓库", blocked is not None and blocked.status == 409)
        # 换目标后释放引用
        saved4, exc, _ = call(conn, admin, "api_dm_sync_scheduler_config_save",
                              body={"revision": 4, "config": base_config(enabled=True, warehouse="WMWHSE2")})
        check("换目标仓库保存成功 revision=5", exc is None and saved4["scheduler"]["revision"] == 5, exc and exc.message)
        check("原仓库引用已释放", sc.references_warehouse(conn, "WMWHSE1") is False)
        h = FakeHandler(conn, admin, {"enabled": 0})
        try:
            h.api_wh_warehouse_update(type("M", (), {"group": lambda self, i: str(w1["id"])})(), None)
            released = True
        except ApiError as err:
            released = False
            print("    detail:", err.message)
        check("原仓库可停用", released)
        runtime2, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime", headers={"X-DM-Token": tok})
        check("runtime 使用新仓库 WMWHSE2", exc is None and runtime2["warehouse"]["code"] == "WMWHSE2",
              exc and exc.message or runtime2 and runtime2.get("warehouse"))
        # 直接模拟数据异常，验证 runtime 拒绝停用目标
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE2'")
        _, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime", headers={"X-DM-Token": tok})
        check("目标仓库事后被停用时 runtime 409", exc is not None and exc.status == 409 and "停用" in exc.message,
              exc and exc.message)
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE2'")

        print("== 用户页分支选项 ==")
        bh = FakeHandler(conn, admin, {"name": "广州测试分公司", "code": "GZT"})
        bh.api_wh_branch_create(None, None)
        bid = bh.result["id"]
        users_res, exc, _ = call(conn, admin, "api_users")
        check("api_users 返回 branches 下拉选项",
              exc is None and any(b["id"] == bid and b["name"] == "广州测试分公司" for b in users_res["branches"]),
              exc and exc.message or users_res and users_res.get("branches"))
        check("api_users 用户行包含 branch 字段", all("branch_id" in u and "branch_name" in u for u in users_res["rows"]))

        print("== 配置损坏保护 ==")
        db.set_meta(conn, sc.META_KEY, "{broken")
        _, exc, _ = call(conn, admin, "api_wh_config")
        check("配置损坏时接口返回 500 而不是误判未配置", exc is not None and exc.status == 500, exc and exc.message)
        _, exc, _ = call(conn, None, "handle_dm_sync_scheduler_runtime", headers={"X-DM-Token": tok})
        check("配置损坏时 runtime 500", exc is not None and exc.status == 500, exc and exc.message)
        try:
            sc.save_config(conn, {"revision": 0, "config": base_config()}, admin)
        except sc.SchedulerConfigError as err:
            check("配置损坏时不允许 revision=0 覆盖", err.status == 500, err.message)
        else:
            check("配置损坏时不允许 revision=0 覆盖", False)
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        db._local.conn = old[2]
        shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
