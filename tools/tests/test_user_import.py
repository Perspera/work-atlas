# -*- coding: utf-8 -*-
"""用户批量导入测试。

覆盖点：
- 空密码自动生成临时密码，并符合密码策略；
- 角色预设物化、用户组写入、停用状态回写；
- 未知用户组只提示不阻塞；
- 文件内重复、库内已存在、非法账号/密码/角色/状态逐行报错；
- 写入过程异常时整批回滚。

用法：
    python tools/tests/test_user_import.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.admin_mixin import AdminMixin  # noqa: E402
from backend.core import auth  # noqa: E402
from backend.core import db  # noqa: E402
from backend.domain import user_import  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _fresh_db():
    tmp = tempfile.mkdtemp(prefix="user_import_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    return conn


def _rows():
    return [
        ["账号", "姓名", "初始密码", "角色", "用户组", "状态"],
        ["alice", "Alice", "", "登记员", "操作员", "启用"],
        ["bob", "Bob", "", "只读", "不存在组", "停用"],
        ["alice", "重复", "", "只读", "", "启用"],
        ["carol", "Carol", "123", "只读", "", "启用"],
        ["bad name", "Bad", "Abcd1234", "只读", "", "启用"],
        ["dave", "Dave", "Abcd1234", "管理员", "操作员,也不存在", "启用"],
    ]


def _main_import():
    conn = _fresh_db()
    conn.execute("INSERT INTO groups(name) VALUES('操作员')")
    auth.create_user(conn, "existing", "Existing", "Abcd1234", role="viewer")

    result = user_import.import_users(conn, _rows())
    created = {item["username"]: item for item in result["created"]}
    check("成功导入 3 个用户", len(result["created"]) == 3, result["created"])
    check("总行数 6", result["total"] == 6, result["total"])
    check("失败 3 行", len(result["errors"]) == 3, result["errors"])
    check("未知组提示 2 条", len(result["warnings"]) == 2, result["warnings"])
    check("alice 生成临时密码", bool(created.get("alice", {}).get("password")))
    check("临时密码符合策略",
          auth.password_problem(created.get("alice", {}).get("password")) is None)
    check("角色登记员已落库",
          auth.get_user_by_username(conn, "alice")["display_name"] == "Alice")
    alice = auth.get_user_by_username(conn, "alice")
    alice_perms = auth.effective_permissions(conn, alice["id"])
    check("登记员预设生效", "action.waves.create" in alice_perms, sorted(alice_perms))
    check("alice 加入操作员组",
          conn.execute(
              "SELECT COUNT(*) FROM group_members gm JOIN groups g ON g.id=gm.group_id "
              "WHERE gm.user_id=? AND g.name='操作员'", (alice["id"],)
          ).fetchone()[0] == 1)
    check("alice 首次登录需改密", bool(alice["must_change_pwd"]))
    bob = auth.get_user_by_username(conn, "bob")
    check("bob 状态为停用", bob["status"] == "disabled", bob["status"])
    dave = auth.get_user_by_username(conn, "dave")
    dave_perms = auth.effective_permissions(conn, dave["id"])
    check("管理员预设生效", "action.users.manage" in dave_perms)
    check("未知组未写入",
          conn.execute("SELECT COUNT(*) FROM group_members WHERE user_id=?", (dave["id"],)).fetchone()[0] == 1)
    check("alice 重复行报错", any(item["username"] == "alice" for item in result["errors"]))
    check("carol 密码太短报错", any(item["username"] == "carol" for item in result["errors"]))
    check("非法账号报错", any(item["username"] == "bad name" for item in result["errors"]))
    conn.close()


def _missing_header():
    conn = _fresh_db()
    try:
        user_import.import_users(conn, [["姓名", "角色"], ["张三", "只读"]])
        check("缺少账号列应报错", False)
    except ValueError as exc:
        check("缺少账号列应报错", "账号" in str(exc), str(exc))
    finally:
        conn.close()


def _rollback():
    conn = _fresh_db()
    rows = [
        ["账号", "姓名", "初始密码", "角色"],
        ["rollback1", "R1", "Abcd1234", "只读"],
        ["rollback2", "R2", "Abcd1234", "只读"],
    ]
    original = user_import.auth.create_user
    calls = {"count": 0}

    def flaky(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("模拟写入失败")
        return original(*args, **kwargs)

    user_import.auth.create_user = flaky
    try:
        try:
            user_import.import_users(conn, rows)
            check("写入异常应抛出", False)
        except RuntimeError:
            check("写入异常应抛出", True)
    finally:
        user_import.auth.create_user = original
    left = conn.execute(
        "SELECT COUNT(*) FROM users WHERE username IN ('rollback1','rollback2')"
    ).fetchone()[0]
    check("异常时整批回滚", left == 0, left)
    conn.close()


def _handler_import():
    conn = _fresh_db()
    conn.execute(
        "INSERT INTO users(id, username, display_name, pwd_hash, salt) VALUES(1,'admin','Admin','x','y')"
    )

    class Fake:
        def __init__(self):
            self.conn = conn
            self.user = {"id": 1, "username": "admin"}
            self.body = b""
            self.out = None

        def require(self, *codes):
            return None

        def read_body(self):
            return self.body

        def client_ip(self):
            return "127.0.0.1"

        def json_out(self, data):
            self.out = data

    fake = Fake()
    fake.body = (
        "账号,姓名,初始密码,角色,用户组,状态\r\n"
        "api_user,接口导入,,只读,,启用\r\n"
    ).encode("utf-8-sig")
    AdminMixin.api_users_import(fake, None, None)
    check("接口 handler 返回导入结果", fake.out is not None and len(fake.out["created"]) == 1, fake.out)
    check("接口 handler 创建用户", auth.get_user_by_username(conn, "api_user") is not None)
    check("接口 handler 写入审计",
          conn.execute("SELECT COUNT(*) FROM audit_log WHERE action='user.import'").fetchone()[0] == 1)

    fake.body = b""
    try:
        AdminMixin.api_users_import(fake, None, None)
        check("空文件应报错", False)
    except Exception as exc:
        check("空文件应报错", getattr(exc, "status", None) == 400, str(exc))
    conn.close()


def main():
    _main_import()
    _missing_header()
    _rollback()
    _handler_import()
    print()
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
