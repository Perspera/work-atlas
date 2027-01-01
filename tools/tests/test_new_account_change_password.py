"""新账号首次登录改密与仓库切换头（X-Warehouse-Code）的回归测试。

场景：新建账号未绑定分公司（可见仓为空）、首次登录强制改密；共享浏览器
localStorage 残留上一账号选择的 WMWHSE1，请求会带上 X-Warehouse-Code: WMWHSE1。
期望：
- 强制改密账号带越权仓头调 /api/change-password、/api/logout 仍可成功；
- 未改密时其它业务接口仍返回 428（先于仓库头校验，不泄露业务数据）；
- 改密后带越权仓头调数据接口仍 403，不带仓头 200 且范围为空（fail-closed）；
- 普通账号数据接口越权仓头仍 403；登出忽略残留仓头。

运行：
    python tools/tests/test_new_account_change_password.py
"""
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import server as server_mod  # noqa: E402
from backend.core import auth, db  # noqa: E402

WH_A = "WMWHSE1"
WH_B = "WMWHSE3"
OLD_PWD = "Init-Pass-2026!"
NEW_PWD = "New-Pass-2026!"
NOW = "2026-12-31 18:00:00"
_MISSING = object()


class _FakeConnection:
    def __init__(self, request_bytes):
        self._rfile = io.BytesIO(request_bytes)
        self.out = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        if "w" in mode:
            return self.out
        return self._rfile

    def sendall(self, data):
        self.out.write(data)

    def close(self):
        pass

    def settimeout(self, timeout):
        pass


class _FakeServer:
    server_name = "127.0.0.1"
    server_port = 0


class _QuietHandler(server_mod.Handler):
    def log_message(self, fmt, *args):
        pass


def _http(method, path, token=None, body=None, headers=None, client=True):
    raw_body = b""
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    head = ["Host: 127.0.0.1", "Connection: close"]
    if token:
        head.append("Cookie: dash_session=%s" % token)
    if client:
        head.append("X-Dashboard-Client: 1")
    if body is not None:
        head.append("Content-Type: application/json; charset=utf-8")
        head.append("Content-Length: %d" % len(raw_body))
    for key, value in (headers or {}).items():
        head.append("%s: %s" % (key, value))
    request = ("%s %s HTTP/1.1\r\n%s\r\n\r\n" % (method, path, "\r\n".join(head))).encode("utf-8")
    request += raw_body
    conn = _FakeConnection(request)
    _QuietHandler(conn, ("127.0.0.1", 0), _FakeServer())
    raw = conn.out.getvalue()
    header_blob, _, payload = raw.partition(b"\r\n\r\n")
    status = int(header_blob.split(b"\r\n", 1)[0].split()[1])
    try:
        data = json.loads(payload.decode("utf-8")) if payload else None
    except (UnicodeDecodeError, ValueError):
        data = None
    return status, data


class Env:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="new_account_pwd_test_")
        self._saved = {
            "DB_PATH": db.DB_PATH,
            "DATA_DIR": db.DATA_DIR,
            "now_str": db.now_str,
            "today_str": db.today_str,
            "conn": getattr(db._local, "conn", _MISSING),
        }
        db.DB_PATH = os.path.join(self.tmp, "dashboard.db")
        db.DATA_DIR = self.tmp
        db._local.conn = None
        db.now_str = lambda: NOW
        db.today_str = lambda: NOW[:10]
        self.conn = db.init_db()
        self._seed()

    def _seed(self):
        conn = self.conn
        cur = conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES (?,?,?,?)",
            ("广州分公司", "GZ", NOW, NOW),
        )
        self.gz_branch = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES (?,?,?,?)",
            ("华东分公司", "HD", NOW, NOW),
        )
        self.hd_branch = cur.lastrowid
        conn.execute("DELETE FROM wh_warehouse")
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, ds_id, branch_id, enabled, priority) "
            "VALUES (?,?,?,?,?,1,1)",
            (WH_A, "广州仓", "wmwhse1", 5, self.gz_branch),
        )
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, ds_id, branch_id, enabled, priority) "
            "VALUES (?,?,?,?,?,1,2)",
            (WH_B, "华东仓", "wmwhse3", 5, self.hd_branch),
        )
        conn.commit()

    def make_user(self, username, branch_id=None, must_change=False):
        uid = auth.create_user(
            self.conn, username, username, OLD_PWD, role="viewer", must_change=1 if must_change else 0
        )
        auth.set_password(
            self.conn, uid, OLD_PWD, must_change=1 if must_change else 0, is_default=0
        )
        if branch_id is not None:
            self.conn.execute("UPDATE users SET branch_id=? WHERE id=?", (branch_id, uid))
        self.conn.commit()
        token = auth.create_session(self.conn, uid, "127.0.0.1", "pwd-test", hours=12)
        return uid, token

    def close(self):
        saved = self._saved
        cur = getattr(db._local, "conn", _MISSING)
        if isinstance(cur, sqlite3.Connection):
            try:
                cur.close()
            except Exception:
                pass
        if saved["conn"] is _MISSING:
            try:
                delattr(db._local, "conn")
            except Exception:
                pass
        else:
            db._local.conn = saved["conn"]
        db.DB_PATH = saved["DB_PATH"]
        db.DATA_DIR = saved["DATA_DIR"]
        db.now_str = saved["now_str"]
        db.today_str = saved["today_str"]
        shutil.rmtree(self.tmp, ignore_errors=True)


def main():
    env = Env()
    try:
        # 1) 新账号（未绑定分公司、必须改密）带残留 WMWHSE1 头改密：应成功
        uid, token = env.make_user("new_user", branch_id=None, must_change=True)
        status, data = _http(
            "POST", "/api/change-password", token=token,
            body={"old_password": OLD_PWD, "new_password": NEW_PWD},
            headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data == {"ok": True}, (status, data)
        row = env.conn.execute(
            "SELECT must_change_pwd, pwd_is_default, pwd_hash, salt FROM users WHERE id=?", (uid,)
        ).fetchone()
        assert row["must_change_pwd"] == 0 and row["pwd_is_default"] == 0
        assert auth.verify_password(NEW_PWD, row["pwd_hash"], row["salt"])

        # 2) 改密后带越权仓头仍 403；不带仓头可访问数据接口（范围为空，fail-closed）
        status, data = _http("GET", "/api/meta", token=token, headers={"X-Warehouse-Code": WH_A})
        assert status == 403 and data == {"error": "无权访问所选仓库：%s" % WH_A}, (status, data)
        status, data = _http("GET", "/api/meta", token=token)
        assert status == 200 and isinstance(data, dict), (status, data)

        # 3) 未改密账号：带越权仓头访问业务接口仍先 428（不泄露业务数据）
        _uid2, token2 = env.make_user("new_user2", branch_id=None, must_change=True)
        status, data = _http("GET", "/api/meta", token=token2, headers={"X-Warehouse-Code": WH_A})
        assert status == 428, (status, data)
        status, data = _http("GET", "/api/meta", token=token2)
        assert status == 428, (status, data)

        # 4) 未改密账号带残留仓头登出：应成功而不是 403
        status, data = _http(
            "POST", "/api/logout", token=token2, headers={"X-Warehouse-Code": WH_A}
        )
        assert status == 200 and data == {"ok": True}, (status, data)

        # 5) 普通账号：数据接口越权仓头仍 403；登出忽略残留仓头
        _uid3, token3 = env.make_user("gz_user", branch_id=env.gz_branch, must_change=False)
        status, data = _http("GET", "/api/meta", token=token3, headers={"X-Warehouse-Code": WH_B})
        assert status == 403 and data == {"error": "无权访问所选仓库：%s" % WH_B}, (status, data)
        status, data = _http("GET", "/api/meta", token=token3, headers={"X-Warehouse-Code": WH_A})
        assert status == 200 and isinstance(data, dict), (status, data)
        status, data = _http(
            "POST", "/api/logout", token=token3, headers={"X-Warehouse-Code": WH_B}
        )
        assert status == 200 and data == {"ok": True}, (status, data)

        print("test_new_account_change_password: all checks passed")
    finally:
        env.close()


if __name__ == "__main__":
    main()
