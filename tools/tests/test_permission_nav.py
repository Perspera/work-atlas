# -*- coding: utf-8 -*-
"""权限点与导航对齐测试。

覆盖点：
- 权限目录移除 page.progress / page.trend，新增 page.outbound；
- 老库一次性迁移把 page.sources 的 allow 复制为 page.outbound；
- 显式 deny 不会被迁移覆盖；
- 迁移幂等，重复执行不增加行。

用法：
    python tools/tests/test_permission_nav.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.core import perms  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _schema_db():
    tmp = tempfile.mkdtemp(prefix="perm_nav_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    return conn


def _permission_catalog():
    check("权限点数量与定义一致", len(perms.PERM_CODES) == len(set(perms.PERM_CODES)) and len(perms.PERM_CODES) >= 47, len(perms.PERM_CODES))
    check("新增权限点已登记",
          {"action.parts.import", "action.labor.remark"} <= set(perms.PERM_CODES), sorted(perms.PERM_CODES))
    check("新增 page.outbound", "page.outbound" in perms.PERM_CODES)
    check("新增 page.inbound", "page.inbound" in perms.PERM_CODES and "page.inbound" in perms.PRESETS["viewer"])
    check("移除 page.progress", "page.progress" not in perms.PERM_CODES)
    check("移除 page.trend", "page.trend" not in perms.PERM_CODES)
    viewer = perms.PRESETS["viewer"]
    check("只读预设不含已下线页面", "page.progress" not in viewer and "page.trend" not in viewer)
    check("只读预设不含出库归档", "page.outbound" not in viewer)
    check("页面权限数与导航一致",
          len([code for code in perms.PERM_CODES if code.startswith("page.")]) == 16,
          [code for code in perms.PERM_CODES if code.startswith("page.")])


def _migration():
    conn = _schema_db()
    conn.execute("INSERT INTO users(id, username, display_name, pwd_hash, salt) VALUES(1,'u1','U1','x','y')")
    conn.execute("INSERT INTO users(id, username, display_name, pwd_hash, salt) VALUES(2,'u2','U2','x','y')")
    conn.execute("INSERT INTO groups(id, name) VALUES(1,'G1')")
    conn.execute("INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(1,'page.sources','allow')")
    conn.execute("INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(1,'page.progress','allow')")
    conn.execute("INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(2,'page.sources','deny')")
    conn.execute("INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(2,'page.trend','allow')")
    conn.execute("INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(1,'page.sources','allow')")
    conn.execute("INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(1,'page.trend','allow')")

    db._migrate(conn)

    user_rows = {
        (row["user_id"], row["perm_code"]): row["effect"]
        for row in conn.execute("SELECT user_id, perm_code, effect FROM user_permissions")
    }
    group_rows = {
        (row["group_id"], row["perm_code"]): row["effect"]
        for row in conn.execute("SELECT group_id, perm_code, effect FROM group_permissions")
    }
    check("用户 sources allow 复制出 outbound", user_rows.get((1, "page.outbound")) == "allow")
    check("用户显式 deny 不被复制", (2, "page.outbound") not in user_rows)
    check("用户 sources deny 保留", user_rows.get((2, "page.sources")) == "deny")
    check("组 sources allow 复制出 outbound", group_rows.get((1, "page.outbound")) == "allow")
    check("用户 progress/trend 行被清理",
          all(code not in ("page.progress", "page.trend") for _uid, code in user_rows))
    check("组 progress/trend 行被清理",
          all(code not in ("page.progress", "page.trend") for _gid, code in group_rows))
    check("迁移标记已写入", db.get_meta(conn, "perm_nav_v2") == "1")

    before = len(user_rows), len(group_rows)
    db._migrate(conn)
    after = (
        conn.execute("SELECT COUNT(*) FROM user_permissions").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM group_permissions").fetchone()[0],
    )
    check("迁移幂等", before == after, (before, after))
    conn.close()


def main():
    _permission_catalog()
    _migration()
    print()
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
