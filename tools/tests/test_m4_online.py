# -*- coding: utf-8 -*-
"""M4 线上执行器（tools/m4_online.py）的离线单元测试。

不连接 DataDrive、不改正式库；只验证状态/配置绑定/输入校验/哈希闸门。
真实预检+单事务切换已在 2026-12-25 的副本上联调验证（见窗口前演练记录）。
"""
import argparse
import gzip
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from tools import m4_online as online  # noqa: E402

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


def main():
    tmp = tempfile.mkdtemp(prefix="m4_online_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        seed_before = conn.execute(
            "SELECT branch_id FROM wh_warehouse WHERE code='WMWHSE1'"
        ).fetchone()
        check("fresh init has WMWHSE1 seed", seed_before is not None)
        check("fresh seed branch_id is null (needs binding)", seed_before["branch_id"] is None, dict(seed_before))

        # 模拟云端生产账号：2 个普通活跃账号（未归属）+ 1 个管理员（未归属）
        conn.execute(
            "INSERT INTO users(username, display_name, pwd_hash, salt, status) VALUES "
            "('u_plain1','普通1','x','s','active'),('u_plain2','普通2','x','s','active'),"
            "('u_admin2','管理员2','x','s','active')"
        )
        conn.execute(
            "INSERT INTO user_permissions(user_id, perm_code, effect) "
            "SELECT id,'action.users.manage','allow' FROM users WHERE username='u_admin2'"
        )

        # 1) bind-guangzhou：创建分公司+仓归属；幂等重复调用不重复建分公司
        ns = argparse.Namespace(
            db=db.DB_PATH, warehouse="WMWHSE1", branch_name="尊达广东分公司",
            branch_code="WMWHSE1", branch_id=None, note="广州", out=None,
            assign_unbound_users=False,
        )
        rc = online.cmd_bind_guangzhou(ns)
        check("bind-guangzhou return code 0", rc == 0, rc)
        row = conn.execute(
            "SELECT w.branch_id, w.enabled, b.name, b.code FROM wh_warehouse w "
            "JOIN wh_branch b ON b.id=w.branch_id WHERE w.code='WMWHSE1'"
        ).fetchone()
        check("bind sets branch and enabled", row is not None and row["branch_id"] and row["enabled"] == 1, dict(row) if row else None)
        check("bind creates branch name/code", row["name"] == "尊达广东分公司" and row["code"] == "WMWHSE1", dict(row) if row else None)
        rc2 = online.cmd_bind_guangzhou(ns)
        cnt = conn.execute("SELECT COUNT(*) AS c FROM wh_branch WHERE name='尊达广东分公司'").fetchone()["c"]
        check("bind is idempotent", rc2 == 0 and cnt == 1, (rc2, cnt))
        unbound_after_plain_bind = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE username IN ('u_plain1','u_plain2') AND branch_id IS NULL"
        ).fetchone()["c"]
        check("plain bind does not assign accounts", unbound_after_plain_bind == 2, unbound_after_plain_bind)

        # 1b) 显式 --assign-unbound-users：普通账号归广州分公司，管理员与已有归属不动
        assigned_out = os.path.join(tmp, "bind_assign.json")
        ns_assign = argparse.Namespace(
            db=db.DB_PATH, warehouse="WMWHSE1", branch_name="尊达广东分公司",
            branch_code="WMWHSE1", branch_id=None, note="广州", out=assigned_out,
            assign_unbound_users=True,
        )
        rc = online.cmd_bind_guangzhou(ns_assign)
        with open(assigned_out, "r", encoding="utf-8") as fh:
            bound = json.load(fh)
        assigned_ids = sorted(u["username"] for u in bound["users_bound"])
        plain_branches = [r["branch_id"] for r in conn.execute(
            "SELECT branch_id FROM users WHERE username IN ('u_plain1','u_plain2') ORDER BY id"
        )]
        admin_branch = conn.execute(
            "SELECT branch_id FROM users WHERE username='u_admin2'"
        ).fetchone()["branch_id"]
        check("assign flag binds only unbound non-admin users",
              rc == 0 and assigned_ids == ["u_plain1", "u_plain2"] and bound["users_bound_count"] == 2,
              (rc, assigned_ids, bound.get("users_bound_count")))
        check("assigned users belong to Guangzhou branch", plain_branches == [row["branch_id"], row["branch_id"]], plain_branches)
        check("admin account branch untouched", admin_branch is None, admin_branch)
        check("access summary shows no unbound active nonadmin",
              bound["access"]["active_nonadmins_without_branch"] == 0 and bound["access"]["active_admins"] == 1,
              bound.get("access"))

        # 2) status：只读摘要包含仓库/分公司/计数/quick_check
        out_status = os.path.join(tmp, "status.json")
        rc = online.cmd_status(argparse.Namespace(db=db.DB_PATH, warehouse="WMWHSE1", out=out_status))
        with open(out_status, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        check("status return code 0 and quick_check ok", rc == 0 and st["quick_check"] == "ok", (rc, st.get("quick_check")))
        check("status shows bound branch", st["wh"]["warehouse"]["branch_name"] == "尊达广东分公司", st["wh"]["warehouse"])
        check("status shows zero DM rows before cutover", st["wh"]["queries"]["ship_tracking"]["dm"] == 0 and st["wh"]["queries"]["receipt_putaway"]["dm"] == 0, st["wh"]["queries"])

        # 3) _load_rows：缺少一个查询即拒绝
        bad_rows = os.path.join(tmp, "bad_rows.json.gz")
        with gzip.open(bad_rows, "wt", encoding="utf-8") as fh:
            json.dump({"queries": {"ship_tracking": {"ok": True, "rows": []}}}, fh)
        failed = False
        try:
            online._load_rows(bad_rows)
        except SystemExit:
            failed = True
        check("load_rows rejects missing query", failed)

        # 4) apply：rows 文件与预检报告哈希不一致时必须拒绝，且不写 cutover 台账
        rows = {
            "warehouse": {"code": "WMWHSE1"},
            "window_start": "2026-12-15 00:00:00",
            "window_end": "2026-12-25 00:00:00",
            "queries": {
                "ship_tracking": {"ok": True, "rows": []},
                "receipt_putaway": {"ok": True, "rows": []},
            },
        }
        rows_file = os.path.join(tmp, "rows.json.gz")
        with gzip.open(rows_file, "wt", encoding="utf-8") as fh:
            json.dump(rows, fh)
        report_file = os.path.join(tmp, "preflight.json")
        with open(report_file, "w", encoding="utf-8") as fh:
            json.dump({
                "status": "PASS_WITH_WARNINGS",
                "warehouse": {"code": "WMWHSE1"},
                "window_start": rows["window_start"],
                "window_end": rows["window_end"],
                "extra": {"rows_file_sha256": "0" * 64},
            }, fh)
        backup_file = os.path.join(tmp, "backup.db")
        with open(backup_file, "wb") as fh:
            fh.write(b"dummy-backup")
        ns = argparse.Namespace(
            db=db.DB_PATH, rows_file=rows_file, preflight=report_file,
            backup_path=backup_file, backup_sha256=None, operator="test",
            note="test", mode="online", out=None,
        )
        rejected = False
        try:
            online.cmd_apply(ns)
        except SystemExit as exc:
            rejected = "sha256" in str(exc) or "不一致" in str(exc)
        cutovers = conn.execute("SELECT COUNT(*) AS c FROM dm_cutover_runs").fetchone()["c"]
        check("apply rejects rows/preflight sha mismatch", rejected)
        check("rejected apply writes no cutover run", cutovers == 0, cutovers)

        # 5) apply：非 PASS 的 BLOCKED 预检必须拒绝
        with open(report_file, "w", encoding="utf-8") as fh:
            json.dump({"status": "BLOCKED", "warehouse": {"code": "WMWHSE1"}}, fh)
        blocked = False
        try:
            online.cmd_apply(ns)
        except SystemExit as exc:
            blocked = "BLOCKED" in str(exc)
        check("apply rejects BLOCKED preflight", blocked)
    finally:
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db._local.conn = old[2]
        shutil.rmtree(tmp, ignore_errors=True)

    print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
