# -*- coding: utf-8 -*-
"""为 13 个省级分公司批量创建分公司管理员账号（方案 A：branch_admin 角色，显式 deny scope.all_warehouses）。

默认只读预览（--dry-run）；传 --apply 才在单事务内写入并逐仓只读核验可见范围。

用法示例：
    python tools/create_branch_admins.py --db data/dashboard.db --dry-run
    python tools/create_branch_admins.py --db data/dashboard.db --apply --out-csv /tmp/branch_admins.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import secrets
import string
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend.core import auth  # noqa: E402
from backend.core import db  # noqa: E402
from backend.core import warehouses as wh  # noqa: E402

# 与 2026-12-31 发布的 13 个省级分公司一致（按 wh_branch.code 匹配，不依赖自增 id）
BRANCH_ADMIN_SPECS = (
    ("BR-WMWHSE2", "WMWHSE2", "admin_ln", "辽宁分公司管理员"),
    ("BR-WMWHSE3", "WMWHSE3", "admin_js", "江苏分公司管理员"),
    ("BR-WMWHSE4", "WMWHSE4", "admin_hb", "湖北分公司管理员"),
    ("BR-WMWHSE6", "WMWHSE6", "admin_hn", "湖南分公司管理员"),
    ("BR-WMWHSE7", "WMWHSE7", "admin_sn", "陕西分公司管理员"),
    ("BR-WMWHSE9", "WMWHSE9", "admin_yn", "云南分公司管理员"),
    ("BR-WMWHSE10", "WMWHSE10", "admin_he", "河北分公司管理员"),
    ("BR-WMWHSE11", "WMWHSE11", "admin_sd", "山东分公司管理员"),
    ("BR-WMWHSE12", "WMWHSE12", "admin_xj", "新疆分公司管理员"),
    ("BR-WMWHSE13", "WMWHSE13", "admin_zj", "浙江分公司管理员"),
    ("BR-WMWHSE14", "WMWHSE14", "admin_cq", "重庆分公司管理员"),
    ("BR-WMWHSE15", "WMWHSE15", "admin_ha", "河南分公司管理员"),
    ("BR-WMWHSE17", "WMWHSE17", "admin_gs", "甘肃分公司管理员"),
)


def _gen_temp_password(length=12):
    """生成满足口令策略（含大小写字母与数字）的随机临时密码。"""
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    pool = upper + lower + digits
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
    ] + [secrets.choice(pool) for _ in range(max(8, int(length)) - 3)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _lookup_branches(conn):
    return {
        row["code"]: dict(row)
        for row in conn.execute("SELECT id, code, name FROM wh_branch")
    }


def provision_branch_admins(conn, specs=BRANCH_ADMIN_SPECS, apply=False, operator="ops-cli"):
    """预览或创建分公司管理员，并执行只读仓库范围校验。"""
    branches = _lookup_branches(conn)
    plan = []
    missing_branches = []

    for branch_code, expected_wh, username, display_name in specs:
        branch = branches.get(branch_code)
        if not branch:
            missing_branches.append(branch_code)
            continue
        existing = auth.get_user_by_username(conn, username)
        plan.append(
            {
                "branch_code": branch_code,
                "branch_id": int(branch["id"]),
                "branch_name": branch["name"],
                "expected_warehouse": expected_wh,
                "username": username,
                "display_name": display_name,
                "exists": bool(existing),
                "existing_uid": int(existing["id"]) if existing else None,
            }
        )

    if missing_branches:
        raise RuntimeError("缺少以下分公司记录，请先在组织与仓库中创建：%s" % ", ".join(missing_branches))

    created = []
    skipped = []
    if not apply:
        return {
            "apply": False,
            "planned": [item for item in plan if not item["exists"]],
            "skipped": [item for item in plan if item["exists"]],
            "created": [],
            "verified": [],
        }

    actor = {"id": None, "username": operator}
    with db.transaction(conn):
        for item in plan:
            if item["exists"]:
                skipped.append(item)
                continue
            temp_pwd = _gen_temp_password(12)
            uid = auth.create_user(
                conn,
                item["username"],
                item["display_name"],
                temp_pwd,
                role="branch_admin",
                must_change=1,
            )
            wh.set_user_branch(conn, uid, item["branch_id"])
            db.audit(
                conn,
                actor,
                "cli:create_branch_admins",
                "user.create",
                item["username"],
                json.dumps(
                    {
                        "role": "branch_admin",
                        "branch_id": item["branch_id"],
                        "branch_code": item["branch_code"],
                    },
                    ensure_ascii=False,
                ),
            )
            created.append(
                {
                    **item,
                    "user_id": int(uid),
                    "temp_password": temp_pwd,
                }
            )
        if created:
            db.bump_version(conn)

    verified = []
    for item in created + [
        {**s, "user_id": s["existing_uid"]} for s in skipped if s.get("existing_uid")
    ]:
        uid = int(item["user_id"])
        u_row = dict(auth.get_user(conn, uid))
        is_hq = wh.is_hq_user(conn, uid)
        codes = wh.effective_warehouse_codes(conn, u_row)
        scope_key = wh.cache_scope_key(conn, u_row)
        ok = (not is_hq) and (codes == [item["expected_warehouse"]])
        verified.append(
            {
                "username": item["username"],
                "user_id": uid,
                "branch_code": item["branch_code"],
                "is_hq": is_hq,
                "warehouse_codes": codes,
                "cache_scope_key": scope_key,
                "ok": ok,
            }
        )
        if not ok:
            raise RuntimeError(
                "账号 %s 权限范围校验失败：is_hq=%s codes=%s expected=%s"
                % (item["username"], is_hq, codes, [item["expected_warehouse"]])
            )

    return {
        "apply": True,
        "planned": [],
        "skipped": skipped,
        "created": created,
        "verified": verified,
    }


def _write_csv(path, created_rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["username", "display_name", "branch_code", "branch_name", "warehouse_code", "temp_password"])
        for row in created_rows:
            writer.writerow(
                [
                    row["username"],
                    row["display_name"],
                    row["branch_code"],
                    row["branch_name"],
                    row["expected_warehouse"],
                    row["temp_password"],
                ]
            )


def main(argv=None):
    parser = argparse.ArgumentParser(description="为 13 个分公司批量创建 branch_admin 账号")
    parser.add_argument("--db", default=None, help="SQLite 业务库路径（默认使用系统配置路径）")
    parser.add_argument("--apply", action="store_true", help="实际写入数据库（不传仅预览）")
    parser.add_argument("--out-csv", default=None, help="将新建账号与初始临时密码写入 CSV 文件（仅生成一次）")
    args = parser.parse_args(argv)

    if args.db:
        db.DB_PATH = os.path.abspath(args.db)
    conn = db.init_db()
    try:
        result = provision_branch_admins(conn, apply=args.apply)
        if args.apply and args.out_csv and result["created"]:
            _write_csv(args.out_csv, result["created"])
        print(
            json.dumps(
                {
                    "apply": result["apply"],
                    "planned_count": len(result["planned"]),
                    "created_count": len(result["created"]),
                    "skipped_count": len(result["skipped"]),
                    "verified_ok": all(v["ok"] for v in result["verified"]),
                    "out_csv": args.out_csv if (args.apply and args.out_csv and result["created"]) else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
