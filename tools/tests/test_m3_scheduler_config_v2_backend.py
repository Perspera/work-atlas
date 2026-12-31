# -*- coding: utf-8 -*-
"""后端调度配置 v2（多仓）保存 / 运行配置 / 仓库引用 单测（临时库，不联网）。"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from backend.core import auth, db  # noqa: E402
from backend.dm_sync import scheduler_config as sc  # noqa: E402


def v2_cfg(codes=("WMWHSE1", "WMWHSE2")):
    items = []
    for i, code in enumerate(codes):
        items.append({
            "code": code, "enabled": True, "phase": i,
            "active_start": "08:05", "active_end": "20:55",
            "ship": {"interval_min": 5 if i == 0 else 15, "window_days": 3},
            "receipt": {"interval_min": 20, "offset_ticks": 1 if i == 0 else 0, "window_days": 5},
        })
    return {"version": 2, "enabled": True, "schedule_utc_offset": "+08:00",
            "workers": 2, "phase_count": 8, "warehouses": items}


def main():
    tmp = tempfile.mkdtemp(prefix="dm_sched_v2_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        uid = auth.create_user(conn, "m3admin", "M3管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (uid, "action.users.manage", "allow"))
        admin = auth.get_user(conn, uid)
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code IN ('WMWHSE1','WMWHSE2')")

        saved = sc.save_config(conn, {"revision": 0, "config": v2_cfg()}, admin, "127.0.0.1")
        assert saved["revision"] == 1 and saved["config"]["version"] == 2
        got = sc.get_config(conn)
        assert got["configured"] and got["config"]["version"] == 2 and len(got["config"]["warehouses"]) == 2
        assert sc.references_warehouse(conn, "WMWHSE1") is True
        assert sc.references_warehouse(conn, "WMWHSE2") is True
        assert sc.references_warehouse(conn, "WMWHSE9") is False

        rt = sc.runtime_config(conn)
        assert rt["revision"] == 1 and rt["config"]["version"] == 2
        assert rt["warehouse"]["code"] == "WMWHSE1"
        assert [w["code"] for w in rt["warehouses"]] == ["WMWHSE1", "WMWHSE2"]
        for w in rt["warehouses"]:
            assert w.get("schema") and w.get("ds_id") and w.get("name")
        assert rt["warehouses"][0]["enabled"] is True and rt["warehouses"][1]["enabled"] is True

        # 更新为只含 WMWHSE1：WMWHSE2 引用释放、运行配置只剩一个
        saved2 = sc.save_config(conn, {"revision": 1, "config": v2_cfg(("WMWHSE1",))}, admin)
        assert saved2["revision"] == 2
        assert sc.references_warehouse(conn, "WMWHSE2") is False
        rt2 = sc.runtime_config(conn)
        assert [w["code"] for w in rt2["warehouses"]] == ["WMWHSE1"]

        # 未知仓库被拒，revision 不变
        try:
            sc.save_config(conn, {"revision": 2, "config": v2_cfg(("WMWHSE1", "WMXX99"))}, admin)
            raise AssertionError("未知仓库应被拒绝")
        except sc.SchedulerConfigError as exc:
            assert "WMXX99" in str(exc), exc
        assert sc.get_config(conn)["revision"] == 2

        # 旧 revision 冲突
        try:
            sc.save_config(conn, {"revision": 1, "config": v2_cfg()}, admin)
            raise AssertionError("旧 revision 应冲突")
        except sc.SchedulerConfigConflict:
            pass

        # v1 仍可保存并运行（回退兼容）
        s1 = sc.save_config(conn, {"revision": 2, "config": {
            "version": 1, "enabled": True, "warehouse": "WMWHSE1",
            "active_start": "08:05", "active_end": "20:05",
            "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
            "workers": 2, "schedule_utc_offset": "+08:00"}}, admin)
        assert s1["revision"] == 3
        rt1 = sc.runtime_config(conn)
        assert rt1["warehouse"]["code"] == "WMWHSE1" and "warehouses" not in rt1
        assert sc.references_warehouse(conn, "WMWHSE2") is False
        print("PASSED test_m3_scheduler_config_v2_backend")
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        db._local.conn = old[2]
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
