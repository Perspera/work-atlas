# -*- coding: utf-8 -*-
"""权限合并口径测试：组权限 + 用户直接权限，拒绝优先。

覆盖点：
- group_permissions / direct_permissions 各取各的来源，不混在一起；
- merge_permissions =（组允许 ∪ 直接允许）−（组拒绝 ∪ 直接拒绝）；
- 组拒绝可覆盖用户直接允许，用户直接拒绝可覆盖组允许；
- effective_permissions 与 merge_permissions 结果一致；
- 无组 / 无直接权限时退化为另一侧。

用法：
    python tools/tests/test_permission_effective.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import auth, db  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _schema_db():
    tmp = tempfile.mkdtemp(prefix="perm_effective_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    return conn


def _grant(conn, table, id_col, target_id, mapping):
    for code, effect in mapping.items():
        conn.execute(
            "INSERT INTO %s(%s, perm_code, effect) VALUES(?,?,?)" % (table, id_col),
            (target_id, code, effect),
        )


def main():
    conn = _schema_db()
    conn.execute("INSERT INTO users(id, username, display_name, pwd_hash, salt) VALUES(1,'u1','U1','x','y')")
    conn.execute("INSERT INTO users(id, username, display_name, pwd_hash, salt) VALUES(2,'u2','U2','x','y')")
    conn.execute("INSERT INTO users(id, username, display_name, pwd_hash, salt) VALUES(3,'u3','U3','x','y')")
    conn.execute("INSERT INTO groups(id, name) VALUES(1,'组一')")
    conn.execute("INSERT INTO groups(id, name) VALUES(2,'组二')")
    conn.execute("INSERT INTO group_members(group_id, user_id) VALUES(1,1)")
    conn.execute("INSERT INTO group_members(group_id, user_id) VALUES(2,1)")

    # 组一：允许 page.users/page.waves/action.x，拒绝 page.audit
    _grant(conn, "group_permissions", "group_id", 1, {
        "page.users": "allow", "page.waves": "allow",
        "action.x": "allow", "page.audit": "deny",
    })
    # 组二：允许 page.waves（与组一重复）/page.orders，拒绝 action.y
    _grant(conn, "group_permissions", "group_id", 2, {
        "page.waves": "allow", "page.orders": "allow", "action.y": "deny",
    })
    # 用户 1 直接：允许 page.users/page.amount/action.y，拒绝 page.waves/action.x
    _grant(conn, "user_permissions", "user_id", 1, {
        "page.users": "allow", "page.amount": "allow", "action.y": "allow",
        "page.waves": "deny", "action.x": "deny",
    })
    # 用户 2 只靠组；用户 3 只有直接权限
    conn.execute("INSERT INTO group_members(group_id, user_id) VALUES(2,2)")
    _grant(conn, "user_permissions", "user_id", 3, {"page.sources": "allow", "page.outbound": "deny"})

    ga, gd = auth.group_permissions(conn, 1)
    da, dd = auth.direct_permissions(conn, 1)
    check("组允许并集正确", ga == {"page.users", "page.waves", "page.orders", "action.x"}, sorted(ga))
    check("组拒绝并集正确", gd == {"page.audit", "action.y"}, sorted(gd))
    check("直接允许只含用户自身", da == {"page.users", "page.amount", "action.y"}, sorted(da))
    check("直接拒绝只含用户自身", dd == {"page.waves", "action.x"}, sorted(dd))

    merged = auth.merge_permissions(ga, gd, da, dd)
    expected = {"page.users", "page.orders", "page.amount"}
    check("合并口径：先并集再扣拒绝", merged == expected, sorted(merged))
    check("组拒绝覆盖直接允许（action.y）", "action.y" not in merged)
    check("直接拒绝覆盖组允许（page.waves/action.x）", not ({"page.waves", "action.x"} & merged))
    check("重复授予不产生重复项", len(merged) == len(set(merged)))

    effective = auth.effective_permissions(conn, 1)
    check("effective_permissions 与 merge 一致", effective == merged, sorted(effective))

    ga2, gd2 = auth.group_permissions(conn, 2)
    da2, dd2 = auth.direct_permissions(conn, 2)
    check("无直接权限时只取组权限",
          auth.effective_permissions(conn, 2) == ga2 - gd2, sorted(auth.effective_permissions(conn, 2)))

    ga3, gd3 = auth.group_permissions(conn, 3)
    da3, dd3 = auth.direct_permissions(conn, 3)
    check("无组时只取直接权限",
          auth.effective_permissions(conn, 3) == da3 - dd3, sorted(auth.effective_permissions(conn, 3)))
    check("无组用户组权限为空", not ga3 and not gd3)
    check("无直接权限用户直接权限为空", not da2 and not dd2)

    conn.close()
    print()
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
