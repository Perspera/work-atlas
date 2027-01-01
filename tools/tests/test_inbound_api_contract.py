# -*- coding: utf-8 -*-
"""入库总览接口级 / 权限级契约测试（隔离临时 SQLite，不联网、不写真实库）。

全部请求经真实 ``backend.server.Handler`` 分发（Cookie 会话、权限点、客户端标识、
仓库范围 TEMP VIEW、路由匹配），只把 HTTP socket 换成内存缓冲。

覆盖路由：
- GET  /api/inbound/board
- POST /api/inbound/load-eta
- GET/PUT /api/inbound/alert-config
- POST /api/inbound/alert-config/confirm

运行：
    cd D:\\projects\\work-atlas
    .venv\\Scripts\\python.exe tools\\tests\\test_inbound_api_contract.py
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

from backend.core import auth, db, snapshots  # noqa: E402
from backend.domain import inbound_board  # noqa: E402
from backend import server as server_mod  # noqa: E402

WH_A = "WMWHSE1"   # 广州分公司仓（有快照数据、有超期未收）
WH_A2 = "WMWHSE2"  # 同一分公司第二仓（无快照数据）
WH_B = "WMWHSE3"   # 另一分公司仓（有快照数据、有超期未收）
ANCHOR = "2026-12-30"
NOW = "2026-12-31 08:00:00"
SNAP_NOW = "2026-12-30 19:45:00"
PASSWORD = "Contract-Test-2026!"
ALERT_KEYS = [
    "transit_unconfirmed_overdue",
    "box_unshipped_overdue",
    "arrived_not_received_overdue",
    "unreceived_overdue",
    "pending_putaway_overdue",
]
_MISSING = object()


# --------------------------------------------------------------------------- #
# HTTP 内存 harness：真实 Handler + 假 socket
# --------------------------------------------------------------------------- #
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
    def log_message(self, fmt, *args):  # 静默，避免测试输出刷请求日志
        pass


def _http(_env, method, path, token=None, body=None, headers=None, client=True):
    """发一个内存 HTTP 请求，返回 (status, json_or_none, raw_bytes)。

    第一个参数保留为显式环境占位（_env），方便断言请求只落在当前隔离库。
    """
    raw_body = b""
    if body is not None:
        if isinstance(body, bytes):
            raw_body = body
        else:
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
    status_line = header_blob.split(b"\r\n", 1)[0]
    status = int(status_line.split()[1])
    try:
        data = json.loads(payload.decode("utf-8")) if payload else None
    except (UnicodeDecodeError, ValueError):
        data = None
    return status, data, raw


# --------------------------------------------------------------------------- #
# 隔离环境
# --------------------------------------------------------------------------- #
class Env:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="inbound_api_contract_")
        self._saved = {
            "DB_PATH": db.DB_PATH,
            "DATA_DIR": db.DATA_DIR,
            "now_str": db.now_str,
            "today_str": db.today_str,
            "snapshot_env": os.environ.get("DM_SNAPSHOT_FILE"),
            "_local": {
                name: getattr(db._local, name, _MISSING)
                for name in ("conn", "staging_conn", "staging_conn_path")
            },
        }
        db.DB_PATH = os.path.join(self.tmp, "dashboard.db")
        db.DATA_DIR = self.tmp
        # 快照库路径优先读 DM_SNAPSHOT_FILE；显式指到临时目录，绝不碰真实库。
        os.environ["DM_SNAPSHOT_FILE"] = os.path.join(self.tmp, "dm_snapshots.db")
        db._local.conn = None
        db._local.staging_conn = None
        db._local.staging_conn_path = None
        db.now_str = lambda: NOW
        db.today_str = lambda: NOW[:10]
        inbound_board.clear_board_cache()
        self.conn = db.init_db()
        self.users = {}
        self._seed()

    # ------------------------------ 数据准备 ------------------------------ #
    def _make_user(self, username, display_name, role, branch_id=None):
        uid = auth.create_user(self.conn, username, display_name, PASSWORD, role=role, must_change=0)
        auth.set_password(self.conn, uid, PASSWORD, must_change=0, is_default=0)
        if branch_id is not None:
            self.conn.execute("UPDATE users SET branch_id=? WHERE id=?", (branch_id, uid))
        token = auth.create_session(self.conn, uid, "127.0.0.1", "contract-test", hours=12)
        self.users[username] = {"id": uid, "token": token}
        return uid

    def token(self, username):
        return self.users[username]["token"]

    def _seed(self):
        conn = self.conn
        stamp = NOW
        cur = conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES (?,?,?,?)",
            ("广州分公司", "GZ", stamp, stamp),
        )
        gz_branch = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES (?,?,?,?)",
            ("华东分公司", "HD", stamp, stamp),
        )
        hd_branch = cur.lastrowid
        conn.execute("UPDATE wh_warehouse SET enabled=1")
        conn.execute(
            "UPDATE wh_warehouse SET branch_id=? WHERE code IN (?,?)", (gz_branch, WH_A, WH_A2)
        )
        conn.execute("UPDATE wh_warehouse SET branch_id=? WHERE code=?", (hd_branch, WH_B))

        self._make_user("admin", "管理员", "admin")
        self._make_user("gz_user", "广州仓管", "viewer", gz_branch)
        self._make_user("hd_user", "华东仓管", "viewer", hd_branch)
        self._make_user("no_inbound", "无入库权限", "viewer", gz_branch)
        self._make_user("unassigned", "未绑定分公司", "viewer", None)
        conn.execute(
            "DELETE FROM user_permissions WHERE user_id=? AND perm_code=?",
            (self.users["no_inbound"]["id"], "page.inbound"),
        )

        conn.execute("INSERT INTO part_master(sku, part_name, price) VALUES (?,?,?)", ("SKU-A", "前灯总成", 100.0))
        line_sql = (
            "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, part_name, suggest_loc, "
            "qty_recv, qty_put, recv_date, recv_time, put_date, put_time, authority, ext_no, zone_code, zone_name, "
            "order_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        conn.execute(line_sql, (
            WH_A, "R-A1", "SKU-A", "前灯总成", "F11-01-A01", 10, 0, "2026-12-25", "2026-12-25 09:00:00",
            "", "", "dm", "W3000001", "F", "散件区", "常规订单入库",
        ))
        conn.execute(line_sql, (
            WH_B, "R-B1", "SKU-A", "前灯总成", "F11-01-A01", 7, 0, "2026-12-27", "2026-12-27 10:00:00",
            "", "", "dm", "W3000002", "F", "散件区", "常规订单入库",
        ))

        # 快照库：A、B 两仓都有在途装载单 + 超期未收 ASN；A2 无快照数据。
        sc = snapshots.connect(readonly=False, path=snapshots.snapshot_db_path())
        try:
            box_sql = (
                "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, "
                "confirm_status, arrival_time, sku, qty, qty_received, snapshot_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)"
            )
            unreceived_sql = (
                "INSERT INTO dm_unreceived_balance(warehouse_code, asn_no, sku, asn_type, ext_prefix, "
                "entry_dt, qty_expected, qty_received, asn_status, ext_no, box_count, load_count, "
                "qty_open, snapshot_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            )
            for wh, tag, load_id, plate in (
                (WH_A, "A", "LOAD-A1", "150****0001"),
                (WH_B, "B", "LOAD-B1", "150****0003"),
            ):
                for dataset in ("box_status", "unreceived_balance", "box_unshipped"):
                    sc.execute(
                        "INSERT INTO dm_snapshot_versions(dataset, warehouse_code, snapshot_at, row_count) "
                        "VALUES (?,?,?,?)",
                        (dataset, wh, SNAP_NOW, 1),
                    )
                sc.execute(box_sql, (
                    wh, load_id, "BOX-%s1" % tag, "2026-12-30 10:00:00", plate, "0", "",
                    "SKU-A", 10, 0, SNAP_NOW,
                ))
                sc.execute(unreceived_sql, (
                    wh, "ASN-%s1" % tag, "SKU-A", "01", "W3", "2026-12-01 08:00:00",
                    10, 0, "5", "W3000001", 3, 1, 10, SNAP_NOW,
                ))
        finally:
            sc.close()

    def close(self):
        inbound_board.clear_board_cache()
        saved = self._saved
        for name in ("conn", "staging_conn", "staging_conn_path"):
            value = getattr(db._local, name, _MISSING)
            if isinstance(value, sqlite3.Connection):
                try:
                    value.close()
                except Exception:
                    pass
            old = saved["_local"][name]
            if old is _MISSING:
                try:
                    delattr(db._local, name)
                except Exception:
                    pass
            else:
                setattr(db._local, name, old)
        db.DB_PATH = saved["DB_PATH"]
        db.DATA_DIR = saved["DATA_DIR"]
        db.now_str = saved["now_str"]
        db.today_str = saved["today_str"]
        if saved["snapshot_env"] is None:
            os.environ.pop("DM_SNAPSHOT_FILE", None)
        else:
            os.environ["DM_SNAPSHOT_FILE"] = saved["snapshot_env"]
        shutil.rmtree(self.tmp, ignore_errors=True)


def _audit_rows(env, action=None):
    sql = "SELECT * FROM audit_log"
    args = ()
    if action:
        sql += " WHERE action=?"
        args = (action,)
    return env.conn.execute(sql + " ORDER BY id", args).fetchall()


def _eta_rows(env, warehouse_code=None):
    if warehouse_code is None:
        return env.conn.execute("SELECT * FROM inbound_load_eta ORDER BY warehouse_code, load_id").fetchall()
    return env.conn.execute(
        "SELECT * FROM inbound_load_eta WHERE warehouse_code=? ORDER BY load_id", (warehouse_code,)
    ).fetchall()


def _data_version(env):
    row = env.conn.execute("SELECT value FROM meta WHERE key='data_version'").fetchone()
    return int(row[0]) if row else 1


def _board(env, username, anchor=ANCHOR, headers=None, expect=200):
    token = env.token(username) if username else None
    status, data, raw = _http(env, "GET", "/api/inbound/board?date=%s" % anchor, token=token, headers=headers)
    assert status == expect, "board %s 期望 %s 实际 %s: %r" % (username, expect, status, data)
    return data, raw


def _by_load(board):
    return {row["load_id"]: row for row in board["transit"]["by_load"]}


def _alert_by_key(board):
    return {item["key"]: item for item in board["alerts"]}


def _alert_config_items(threshold_overrides=None):
    overrides = threshold_overrides or {}
    out = []
    for key, _title, value, _unit, _label in inbound_board.ALERT_DEFAULTS:
        out.append({
            "key": key,
            "threshold_value": overrides.get(key, float(value)),
            "enabled": True,
        })
    return out


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
def test_unauthenticated_requests_rejected():
    env = Env()
    try:
        body = {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28", "eta_half": "上午"}
        for token in (None, "bogus-token"):
            status, data, _ = _http(env, "GET", "/api/inbound/board?date=%s" % ANCHOR, token=token)
            assert status == 401 and data == {"error": "未登录"}, (status, data)
            status, data, _ = _http(
                env, "POST", "/api/inbound/load-eta", token=token, body=body, headers=None
            )
            assert status == 401 and data == {"error": "未登录"}, (status, data)
            status, data, _ = _http(env, "GET", "/api/inbound/alert-config", token=token)
            assert status == 401 and data == {"error": "未登录"}, (status, data)
        assert len(_eta_rows(env)) == 0
        assert len(_audit_rows(env)) == 0
    finally:
        env.close()


def test_user_without_inbound_permission_rejected():
    env = Env()
    try:
        body = {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28", "eta_half": "上午"}
        data, _ = _board(env, "no_inbound", expect=403)
        assert data == {"error": "没有权限执行该操作"}, data
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("no_inbound"), body=body
        )
        assert status == 403 and data == {"error": "没有权限执行该操作"}, (status, data)
        # 权限点校验先于参数校验：即便 body 非法也是 403，而不是 400。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("no_inbound"), body=[]
        )
        assert status == 403 and data == {"error": "没有权限执行该操作"}, (status, data)
        assert len(_eta_rows(env)) == 0
        assert len(_audit_rows(env)) == 0
    finally:
        env.close()


def test_write_requires_dashboard_client_header():
    env = Env()
    try:
        body = {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28", "eta_half": "上午"}
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("gz_user"), body=body, client=False
        )
        assert status == 403 and data == {"error": "缺少客户端标识，拒绝写操作"}, (status, data)
        status, data, _ = _http(
            env, "PUT", "/api/inbound/alert-config", token=env.token("admin"),
            body={"warehouse_code": WH_A, "items": _alert_config_items()}, client=False,
        )
        assert status == 403 and data == {"error": "缺少客户端标识，拒绝写操作"}, (status, data)
        assert len(_eta_rows(env)) == 0
        assert len(_audit_rows(env)) == 0
        # 读请求不受客户端标识限制
        data, _ = _board(env, "gz_user", expect=200)
        assert data["available"] is True
    finally:
        env.close()


def test_board_scope_by_branch_multi_warehouse_hq_and_header():
    env = Env()
    try:
        # 分公司用户：只看到本分公司启用仓（A、A2），看不到 B 的装载单/未收/日报。
        data, raw = _board(env, "gz_user")
        assert data["available"] is True
        assert data["scope"] == {"warehouse_codes": [WH_A, WH_A2], "selected_warehouse": ""}, data["scope"]
        assert data["anchor_date"] == ANCHOR
        assert list(_by_load(data)) == ["LOAD-A1"], list(_by_load(data))
        text = raw.decode("utf-8")
        assert "LOAD-B1" not in text and "ASN-B1" not in text
        assert sum(day["receive_qty"] for day in data["daily"]) == 10.0
        # 未确认任何仓：总览不显示阈值预警。
        assert data["thresholds_confirmed"] is False
        assert data["confirmed_warehouses"] == []
        assert data["alerts"] == [] and data["alert_details"] == {}

        # 另一分公司用户：只看到 B。
        data, raw = _board(env, "hd_user")
        assert data["scope"] == {"warehouse_codes": [WH_B], "selected_warehouse": ""}, data["scope"]
        assert list(_by_load(data)) == ["LOAD-B1"], list(_by_load(data))
        text = raw.decode("utf-8")
        assert "LOAD-A1" not in text and "ASN-A1" not in text
        assert sum(day["receive_qty"] for day in data["daily"]) == 7.0

        # 总部管理员（action.users.manage）：不选仓时看到全部启用仓及两仓数据。
        data, _ = _board(env, "admin")
        assert data["available"] is True
        codes = data["scope"]["warehouse_codes"]
        assert WH_A in codes and WH_A2 in codes and WH_B in codes
        assert len(codes) == 16, len(codes)
        assert data["scope"]["selected_warehouse"] == ""
        assert set(_by_load(data)) == {"LOAD-A1", "LOAD-B1"}, set(_by_load(data))
        assert sum(day["receive_qty"] for day in data["daily"]) == 17.0

        # 总部带 X-Warehouse-Code 切到 B：范围为 [B]，只返回 B 数据，selected_warehouse 回显。
        data, raw = _board(env, "admin", headers={"X-Warehouse-Code": WH_B})
        assert data["scope"] == {"warehouse_codes": [WH_B], "selected_warehouse": WH_B}, data["scope"]
        assert list(_by_load(data)) == ["LOAD-B1"], list(_by_load(data))
        text = raw.decode("utf-8")
        assert "LOAD-A1" not in text and "ASN-A1" not in text
        assert sum(day["receive_qty"] for day in data["daily"]) == 7.0

        # 分公司用户切换到本分公司另一个仓：允许缩小范围（A2 无快照，available=False）。
        data, _ = _board(env, "gz_user", headers={"X-Warehouse-Code": WH_A2})
        assert data["scope"] == {"warehouse_codes": [WH_A2], "selected_warehouse": WH_A2}, data["scope"]
        assert data["available"] is False
        assert data["transit"]["by_load"] == []
        assert data["alerts"] == []

        # 分公司用户带不可见仓请求头：403，不返回任何数据。
        data, _ = _board(env, "gz_user", headers={"X-Warehouse-Code": WH_B}, expect=403)
        assert data == {"error": "无权访问所选仓库：%s" % WH_B}, data

        # 未绑定分公司且非总部的普通账号：仓库范围为空，不泄露数据。
        data, _ = _board(env, "unassigned")
        assert data["scope"] == {"warehouse_codes": [], "selected_warehouse": ""}, data["scope"]
        assert data["available"] is False
        assert data["transit"]["by_load"] == []
        assert data["alerts"] == [] and data["alert_details"] == {}
    finally:
        env.close()


def test_board_rejects_invalid_date_query():
    env = Env()
    try:
        for bad, message in (
            ("2026-13-40", "date 不是合法日期"),
            ("2026-02-30", "date 不是合法日期"),
            ("2026/12/27", "date 必须是 YYYY-MM-DD"),
            ("abc", "date 必须是 YYYY-MM-DD"),
        ):
            data, _ = _board(env, "gz_user", anchor=bad, expect=400)
            assert data == {"error": message}, (bad, data)
    finally:
        env.close()


def test_load_eta_cross_warehouse_write_and_clear_denied():
    env = Env()
    try:
        audit_before = len(_audit_rows(env))
        version_before = _data_version(env)
        forbidden = {"error": "无权修改该仓库的预计到货时间"}
        body = {"warehouse_code": WH_B, "load_id": "LOAD-B1", "eta_date": "2026-12-28", "eta_half": "上午"}
        # 广州用户对不可见 B 仓写：403，不落库、不写审计、不推进数据版本。
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=env.token("gz_user"), body=body)
        assert status == 403 and data == forbidden, (status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before

        # 未绑定分公司用户对 A 仓写：同样 403。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("unassigned"),
            body=dict(body, warehouse_code=WH_A, load_id="LOAD-A1"),
        )
        assert status == 403 and data == forbidden, (status, data)
        assert _eta_rows(env) == []

        # 跨仓不泄露存在性：广州用户对 B 仓不存在的 load 仍是 403（权限先于可见性），不是 404。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("gz_user"),
            body={"warehouse_code": WH_B, "load_id": "LOAD-B-NOPE", "eta_date": "2026-12-28", "eta_half": "上午"},
        )
        assert status == 403 and data == forbidden, (status, data)
        assert _eta_rows(env) == []

        # 总部管理员对 B 仓不存在的 load 写：权限通过后可见性校验 → 404，不落库/不审计/不推进版本。
        version_before_nope = _data_version(env)
        audit_before_nope = len(_audit_rows(env))
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("admin"),
            body={"warehouse_code": WH_B, "load_id": "LOAD-B-NOPE", "eta_date": "2026-12-28", "eta_half": "上午"},
        )
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before_nope
        assert _data_version(env) == version_before_nope

        # 总部管理员可给 B 仓写（总部不限仓）。
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=env.token("admin"), body=body)
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_B, "load_id": "LOAD-B1",
            "eta_date": "2026-12-28", "eta_half": "上午",
        }, (status, data)
        rows = _eta_rows(env, WH_B)
        assert len(rows) == 1 and rows[0]["eta_date"] == "2026-12-28" and rows[0]["updated_by"] == "admin"
        version_after_admin = _data_version(env)
        audit_after_admin = len(_audit_rows(env))

        # 广州用户不能覆盖或清空 B 仓已有 ETA。
        for payload in (
            {"warehouse_code": WH_B, "load_id": "LOAD-B1", "eta_date": "2026-12-29", "eta_half": "下午"},
            {"warehouse_code": WH_B, "load_id": "LOAD-B1", "eta_date": "", "eta_half": ""},
        ):
            status, data, _ = _http(
                env, "POST", "/api/inbound/load-eta", token=env.token("gz_user"), body=payload
            )
            assert status == 403 and data == forbidden, (status, data)
        rows = _eta_rows(env, WH_B)
        assert len(rows) == 1
        assert (rows[0]["eta_date"], rows[0]["eta_half"], rows[0]["updated_by"]) == ("2026-12-28", "上午", "admin")
        assert _data_version(env) == version_after_admin
        assert len(_audit_rows(env)) == audit_after_admin

        # A2 是本分公司启用仓但无快照：新口径下看板上没有可设 ETA 的装载单 → 404，不落库/不审计/不推进版本。
        version_before_a2 = _data_version(env)
        audit_before_a2 = len(_audit_rows(env))
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("gz_user"),
            body={"warehouse_code": WH_A2, "load_id": "LOAD-A2-X", "eta_date": "2026-12-28", "eta_half": "下午"},
        )
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        assert _eta_rows(env, WH_A2) == []
        assert len(_audit_rows(env)) == audit_before_a2
        assert _data_version(env) == version_before_a2
    finally:
        env.close()


def test_load_eta_upsert_clear_audit_and_new_contract_for_unknown_load():
    env = Env()
    try:
        token = env.token("gz_user")
        # 1) 新增
        version0 = _data_version(env)
        audit0 = len(_audit_rows(env))
        body = {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28", "eta_half": "上午"}
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=body)
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_A, "load_id": "LOAD-A1",
            "eta_date": "2026-12-28", "eta_half": "上午",
        }, (status, data)
        rows = _eta_rows(env)
        assert len(rows) == 1
        row = rows[0]
        assert (row["warehouse_code"], row["load_id"], row["eta_date"], row["eta_half"]) == (
            WH_A, "LOAD-A1", "2026-12-28", "上午")
        assert row["updated_by"] == "gz_user" and row["updated_at"] == NOW, dict(row)
        assert _data_version(env) == version0 + 1
        audits = _audit_rows(env, "inbound.load_eta.set")
        assert len(audits) == audit0 + 1 == 1
        audit = audits[-1]
        assert audit["username"] == "gz_user" and audit["ip"] == "127.0.0.1", dict(audit)
        assert audit["target"] == "入库预计到货时间 · LOAD-A1", audit["target"]
        detail = json.loads(audit["detail"])
        assert detail == {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28", "eta_half": "上午"}, detail

        # 2) 同一 load 再写：upsert 覆盖，不产生重复行；updated_by 更新为最新操作人。
        body2 = {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-29", "eta_half": "下午"}
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=body2)
        assert status == 200 and data["eta_date"] == "2026-12-29" and data["eta_half"] == "下午", (status, data)
        rows = _eta_rows(env, WH_A)
        assert len(rows) == 1
        assert (rows[0]["eta_date"], rows[0]["eta_half"], rows[0]["updated_by"]) == ("2026-12-29", "下午", "gz_user")
        assert _data_version(env) == version0 + 2
        assert len(_audit_rows(env, "inbound.load_eta.set")) == 2
        assert json.loads(_audit_rows(env, "inbound.load_eta.set")[-1]["detail"])["eta_date"] == "2026-12-29"

        # 管理员写同一 (仓, load) 也走同一行 upsert，updated_by 变为 admin。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=env.token("admin"),
            body={"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-30", "eta_half": "上午"},
        )
        assert status == 200 and data["eta_date"] == "2026-12-30", (status, data)
        rows = _eta_rows(env, WH_A)
        assert len(rows) == 1 and rows[0]["updated_by"] == "admin" and rows[0]["eta_date"] == "2026-12-30"

        # 3) 清空：eta_date 为空 → 删除行；即使带 eta_half 也被忽略并返回空。
        version_before_clear = _data_version(env)
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "", "eta_half": "上午"},
        )
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "", "eta_half": "",
        }, (status, data)
        assert _eta_rows(env, WH_A) == []
        assert _data_version(env) == version_before_clear + 1
        clear_audit = _audit_rows(env, "inbound.load_eta.set")[-1]
        assert clear_audit["target"] == "入库预计到货时间 · LOAD-A1"
        assert json.loads(clear_audit["detail"]) == {
            "warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "", "eta_half": "",
        }

        # 4) 清空不存在的 load：幂等成功，但不写审计、不推进版本（数据未变化）。
        audit_before = len(_audit_rows(env))
        version_before = _data_version(env)
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": "LOAD-NOPE", "eta_date": "", "eta_half": "下午"},
        )
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_A, "load_id": "LOAD-NOPE", "eta_date": "", "eta_half": "",
        }, (status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before

        # 5) 新契约：不在当前看板可见范围的 load 不能写 ETA → 404，不落库/不写审计/不推进版本。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": "LOAD-NOPE", "eta_date": "2026-12-28", "eta_half": "下午"},
        )
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before
    finally:
        env.close()


def test_load_eta_validation_errors_leave_database_untouched():
    env = Env()
    try:
        token = env.token("gz_user")
        base = {"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28", "eta_half": "上午"}
        audit_before = len(_audit_rows(env))
        version_before = _data_version(env)
        cases = [
            ([], "请求体必须是 JSON 对象"),
            (None, "缺少仓库或装载号"),
            ({"load_id": "L1", "eta_date": "2026-12-28", "eta_half": "上午"}, "缺少仓库或装载号"),
            ({"warehouse_code": WH_A, "eta_date": "2026-12-28", "eta_half": "上午"}, "缺少仓库或装载号"),
            (dict(base, load_id="X" * 65), "装载号或仓库不合法"),
            (dict(base, warehouse_code="W" * 33), "装载号或仓库不合法"),
            (dict(base, eta_date="2026-13-40"), "预计到货日期格式应为 YYYY-MM-DD"),
            (dict(base, eta_date="2026/12/28"), "预计到货日期格式应为 YYYY-MM-DD"),
            (dict(base, eta_date="2026-02-30"), "预计到货日期格式应为 YYYY-MM-DD"),
            (dict(base, eta_date="abc"), "预计到货日期格式应为 YYYY-MM-DD"),
            ({"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-28"}, "请选择上午或下午"),
            (dict(base, eta_half=""), "请选择上午或下午"),
            (dict(base, eta_half="晚上"), "请选择上午或下午"),
        ]
        for body, message in cases:
            status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=body)
            assert status == 400 and data == {"error": message}, (body, status, data)
        # 非法 JSON
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=b"{not-json")
        assert status == 400 and data == {"error": "请求体不是合法 JSON"}, (status, data)
        # 所有非法请求均不落库、不写审计、不推进版本。
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before

        # 边界：load_id 恰好 64 字符通过格式校验，但不存在于看板 → 404，不落库/不审计/不推进版本。
        longest = "L" * 64
        version_before_64 = _data_version(env)
        audit_before_64 = len(_audit_rows(env))
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": longest, "eta_date": "2026-12-28", "eta_half": "上午"},
        )
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        assert _eta_rows(env) == []
        # 清空不存在的 64 字符 load：幂等 200，不写审计、不推进版本，库保持干净。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": longest, "eta_date": "", "eta_half": ""},
        )
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_A, "load_id": longest, "eta_date": "", "eta_half": "",
        }, (status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before_64
        assert _data_version(env) == version_before_64
    finally:
        env.close()


def test_board_reflects_load_eta_and_cache_invalidation():
    env = Env()
    try:
        token = env.token("gz_user")
        # 先读一次（可能写入板缓存），确认初始无 ETA。
        data, _ = _board(env, "gz_user")
        row = _by_load(data)["LOAD-A1"]
        assert (row["eta_date"], row["eta_half"]) == ("", ""), row
        assert data["kpi"]["tomorrow"]["loads"] == 0

        # 写入次日（ANCHOR+1=12-31）ETA：缓存必须被清除，board 立即可见，明日期 KPI 计入。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "2026-12-31", "eta_half": "下午"},
        )
        assert status == 200, (status, data)
        data, _ = _board(env, "gz_user")
        row = _by_load(data)["LOAD-A1"]
        assert (row["eta_date"], row["eta_half"]) == ("2026-12-31", "下午"), row
        tomorrow = data["kpi"]["tomorrow"]
        assert tomorrow["eta_date"] == "2026-12-31"
        assert tomorrow["loads"] == 1 and tomorrow["boxes"] == 1, tomorrow
        assert tomorrow["qty"] == 10.0 and tomorrow["amount"] == 1000.0, tomorrow

        # 同一条 ETA 在总部总览（全仓）和分公司二仓视图不串仓。
        admin_board, _ = _board(env, "admin")
        assert _by_load(admin_board)["LOAD-A1"]["eta_date"] == "2026-12-31"
        assert _by_load(admin_board)["LOAD-B1"]["eta_date"] == ""
        hd_board, _ = _board(env, "hd_user")
        assert _by_load(hd_board)["LOAD-B1"]["eta_date"] == ""

        # 清空后缓存同样失效，board 回退为空 ETA，明日期 KPI 归零。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": "LOAD-A1", "eta_date": "", "eta_half": ""},
        )
        assert status == 200, (status, data)
        data, _ = _board(env, "gz_user")
        row = _by_load(data)["LOAD-A1"]
        assert (row["eta_date"], row["eta_half"]) == ("", ""), row
        tomorrow = data["kpi"]["tomorrow"]
        assert tomorrow["loads"] == 0 and tomorrow["boxes"] == 0, tomorrow
        assert tomorrow["qty"] == 0.0 and tomorrow["amount"] == 0.0, tomorrow

        # A2 仓无快照：新口径下写 ETA 被 404 拒绝，不会落到 A2 或污染 A 仓总览。
        version_before_a2 = _data_version(env)
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A2, "load_id": "LOAD-A1", "eta_date": "2026-12-31", "eta_half": "上午"},
        )
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        assert _eta_rows(env, WH_A2) == []
        assert _data_version(env) == version_before_a2
        data, _ = _board(env, "gz_user")
        # gz 用户包含 A、A2 两仓：A 仓仍为空，明日期 KPI 不因被拒绝的 A2 写入变化。
        assert _by_load(data)["LOAD-A1"]["eta_date"] == ""
        assert data["kpi"]["tomorrow"]["loads"] == 0
    finally:
        env.close()


def test_alert_confirm_gates_board_alerts_and_keeps_scope():
    env = Env()
    try:
        admin_token = env.token("admin")
        # 1) 未确认：分公司与总部都不显示任何阈值预警。
        gz, _ = _board(env, "gz_user")
        admin, _ = _board(env, "admin")
        for board in (gz, admin):
            assert board["thresholds_confirmed"] is False
            assert board["confirmed_warehouses"] == []
            assert board["alerts"] == [] and board["alert_details"] == {}

        # 2) 总部确认 A 仓（body 指定目标仓；X-Warehouse-Code 让会话用户走 dict 分支，见报告）。
        audit_before = len(_audit_rows(env))
        version_before = _data_version(env)
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=admin_token,
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200, (status, data)
        assert data["ok"] is True and data["warehouse_code"] == WH_A and data["revision"] == 1, data
        assert data["confirmed_by_name"] == "管理员", data
        assert data["confirmed_at"] == NOW, data
        assert _data_version(env) == version_before + 1
        assert len(_audit_rows(env)) == audit_before + 1
        audit = _audit_rows(env, "inbound.alert_config.confirm")[-1]
        assert audit["username"] == "admin" and audit["target"].startswith("入库预警阈值 · "), dict(audit)
        confirm_detail = json.loads(audit["detail"])
        assert confirm_detail["warehouse_code"] == WH_A and confirm_detail["confirmed_by"] == "admin"
        assert len(confirm_detail["items"]) == 5 and confirm_detail["revision"] == 1

        # 3) 分公司只确认了一个仓：A 仓预警出现，A2 未确认 → thresholds_confirmed=False。
        gz, raw = _board(env, "gz_user")
        assert gz["confirmed_warehouses"] == [WH_A], gz["confirmed_warehouses"]
        assert gz["thresholds_confirmed"] is False
        assert [a["key"] for a in gz["alerts"]] == ALERT_KEYS, [a["key"] for a in gz["alerts"]]
        alerts = _alert_by_key(gz)
        overdue = alerts["unreceived_overdue"]
        assert overdue["count"] == 1 and overdue["threshold"] == 15.0, overdue
        assert set(gz["alert_details"]) == set(ALERT_KEYS)
        rows = gz["alert_details"]["unreceived_overdue"]["rows"]
        assert len(rows) == 1 and rows[0]["warehouse_code"] == WH_A and rows[0]["asn_no"] == "ASN-A1", rows
        assert gz["alert_details"]["unreceived_overdue"]["total"]["orders"] == 1
        assert "ASN-B1" not in raw.decode("utf-8") and "LOAD-B1" not in raw.decode("utf-8")
        # 已收未上架：A 仓 12-25 收货 10 件、未上架，按默认 2 天阈值超期（1 行，只来自 A）。
        put = alerts["pending_putaway_overdue"]
        assert put["count"] == 1 and put["threshold"] == 2.0, put
        put_rows = gz["alert_details"]["pending_putaway_overdue"]["rows"]
        assert len(put_rows) == 1 and put_rows[0].get("warehouse_code") == WH_A, put_rows
        # 其余 3 类在 A 仓无超期数据时仍返回 0 计数，不误报。
        for key in ALERT_KEYS:
            if key not in ("unreceived_overdue", "pending_putaway_overdue"):
                assert alerts[key]["count"] == 0, (key, alerts[key])

        # 4) 总部总览包含 A（已确认）与 B（未确认）：只统计已确认仓，B 的超期 ASN 不计入预警。
        admin, _ = _board(env, "admin")
        assert admin["confirmed_warehouses"] == [WH_A], admin["confirmed_warehouses"]
        assert admin["thresholds_confirmed"] is False
        admin_alerts = _alert_by_key(admin)
        assert admin_alerts["unreceived_overdue"]["count"] == 1, admin_alerts["unreceived_overdue"]
        admin_rows = admin["alert_details"]["unreceived_overdue"]["rows"]
        assert [(r["warehouse_code"], r["asn_no"]) for r in admin_rows] == [(WH_A, "ASN-A1")], admin_rows
        defaults = {k: float(v) for k, _t, v, _u, _l in inbound_board.ALERT_DEFAULTS}
        assert {a["key"]: a["threshold"] for a in admin["alerts"]} == defaults, admin["alerts"]

        # B 仓用户仍看不到任何预警（自己的仓未确认）。
        hd, _ = _board(env, "hd_user")
        assert hd["alerts"] == [] and hd["alert_details"] == {} and hd["confirmed_warehouses"] == []

        # 5) 再确认 A2 仓：广州用户的两仓全部确认 → thresholds_confirmed=True。
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=admin_token,
            body={"warehouse_code": WH_A2}, headers={"X-Warehouse-Code": WH_A2},
        )
        assert status == 200 and data["revision"] == 1 and data["warehouse_code"] == WH_A2, (status, data)
        gz, _ = _board(env, "gz_user")
        assert gz["confirmed_warehouses"] == [WH_A, WH_A2], gz["confirmed_warehouses"]
        assert gz["thresholds_confirmed"] is True
        assert _alert_by_key(gz)["unreceived_overdue"]["count"] == 1
        assert _alert_by_key(gz)["unreceived_overdue"]["threshold"] == 15.0

        # 6) 确认 B 仓：华东用户总览出现 B 仓预警，明细只来自 B，不混入 A。
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=admin_token,
            body={"warehouse_code": WH_B}, headers={"X-Warehouse-Code": WH_B},
        )
        assert status == 200 and data["revision"] == 1 and data["warehouse_code"] == WH_B, (status, data)
        hd, raw = _board(env, "hd_user")
        assert hd["confirmed_warehouses"] == [WH_B] and hd["thresholds_confirmed"] is True
        hd_alerts = _alert_by_key(hd)
        assert hd_alerts["unreceived_overdue"]["count"] == 1, hd_alerts["unreceived_overdue"]
        hd_rows = hd["alert_details"]["unreceived_overdue"]["rows"]
        assert [(r["warehouse_code"], r["asn_no"]) for r in hd_rows] == [(WH_B, "ASN-B1")], hd_rows
        assert "ASN-A1" not in raw.decode("utf-8") and "LOAD-A1" not in raw.decode("utf-8")

        # 再次确认 A 仓为幂等修订：revision 递增，不改范围。
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=admin_token,
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data["revision"] == 2, (status, data)
    finally:
        env.close()


def test_alert_config_requires_users_manage_and_draft_only_affects_board_after_confirm():
    env = Env()
    try:
        # 1) 非管理员（含无 page.inbound 用户）对三个配置接口均 403，且无任何写入/审计。
        snapshot_before = {
            table: env.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
            for table in ("audit_log",)
        }
        for username in ("gz_user", "hd_user", "no_inbound"):
            token = env.token(username)
            status, data, _ = _http(env, "GET", "/api/inbound/alert-config", token=token)
            assert status == 403 and data == {"error": "没有权限执行该操作"}, (username, status, data)
            status, data, _ = _http(
                env, "PUT", "/api/inbound/alert-config", token=token,
                body={"warehouse_code": WH_A, "items": []},
            )
            assert status == 403 and data == {"error": "没有权限执行该操作"}, (username, status, data)
            status, data, _ = _http(
                env, "POST", "/api/inbound/alert-config/confirm", token=token,
                body={"warehouse_code": WH_A},
            )
            assert status == 403 and data == {"error": "没有权限执行该操作"}, (username, status, data)
        assert env.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == snapshot_before["audit_log"]
        sc = snapshots.connect(readonly=True, path=snapshots.snapshot_db_path())
        try:
            for table in ("dm_alert_config", "dm_alert_active", "dm_alert_confirmations"):
                assert sc.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0] == 0, table
        finally:
            sc.close()

        # 2) 管理员 GET：只读，返回 5 类阈值与全部启用仓，不产生确认记录/审计。
        admin_token = env.token("admin")
        status, cfg, _ = _http(env, "GET", "/api/inbound/alert-config", token=admin_token)
        assert status == 200, (status, cfg)
        assert [a["key"] for a in cfg["alerts"]] == ALERT_KEYS, cfg.get("alerts")
        wh_codes = [w["warehouse_code"] for w in cfg["warehouses"]]
        assert WH_A in wh_codes and WH_A2 in wh_codes and WH_B in wh_codes, wh_codes
        assert len(wh_codes) == 16, len(wh_codes)
        assert all(w["confirmed"] is False for w in cfg["warehouses"]), cfg["warehouses"]
        assert env.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == snapshot_before["audit_log"]
        sc = snapshots.connect(readonly=True, path=snapshots.snapshot_db_path())
        try:
            for table in ("dm_alert_config", "dm_alert_active", "dm_alert_confirmations"):
                assert sc.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0] == 0, table
        finally:
            sc.close()

        # 3) 管理员保存草稿：阈值 30 天（A 仓未收已等 29 天，>15 会报，>30 不报），只写草稿不生效。
        items = _alert_config_items({"unreceived_overdue": 30.0})
        version_before = _data_version(env)
        audit_before = len(_audit_rows(env))
        status, data, _ = _http(
            env, "PUT", "/api/inbound/alert-config", token=admin_token,
            body={"warehouse_code": WH_A, "items": items},
        )
        assert status == 200, (status, data)
        assert data == {"ok": True, "warehouse_code": WH_A, "saved_at": NOW}, data
        assert _data_version(env) == version_before + 1
        assert len(_audit_rows(env)) == audit_before + 1
        save_audit = _audit_rows(env, "inbound.alert_config.save")[-1]
        assert save_audit["username"] == "admin" and save_audit["target"].startswith("入库预警阈值 · "), dict(save_audit)
        save_detail = json.loads(save_audit["detail"])
        assert save_detail["warehouse_code"] == WH_A
        saved_item = {x["key"]: x for x in save_detail["items"]}["unreceived_overdue"]
        assert saved_item["threshold_value"] == 30.0 and saved_item["enabled"] is True
        sc = snapshots.connect(readonly=True, path=snapshots.snapshot_db_path())
        try:
            assert sc.execute("SELECT COUNT(*) FROM dm_alert_config WHERE warehouse_code=?", (WH_A,)).fetchone()[0] == 5
            assert sc.execute("SELECT COUNT(*) FROM dm_alert_active").fetchone()[0] == 0
            assert sc.execute("SELECT COUNT(*) FROM dm_alert_confirmations").fetchone()[0] == 0
        finally:
            sc.close()
        # 未确认：草稿阈值不影响 board。
        gz, _ = _board(env, "gz_user")
        assert gz["alerts"] == [] and gz["alert_details"] == {} and gz["thresholds_confirmed"] is False

        # 4) 确认后草稿生效：board 的未收预警阈值为 30、计数归零；仍未确认 A2，所以 thresholds_confirmed=False。
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=admin_token,
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data["revision"] == 1, (status, data)
        sc = snapshots.connect(readonly=True, path=snapshots.snapshot_db_path())
        try:
            active = {
                row[0]: row[1]
                for row in sc.execute(
                    "SELECT alert_key, threshold_value FROM dm_alert_active WHERE warehouse_code=?", (WH_A,)
                )
            }
            assert active["unreceived_overdue"] == 30.0 and len(active) == 5, active
        finally:
            sc.close()
        gz, _ = _board(env, "gz_user")
        assert gz["confirmed_warehouses"] == [WH_A] and gz["thresholds_confirmed"] is False
        alerts = _alert_by_key(gz)
        assert alerts["unreceived_overdue"]["threshold"] == 30.0, alerts["unreceived_overdue"]
        assert alerts["unreceived_overdue"]["count"] == 0, alerts["unreceived_overdue"]
        assert gz["alert_details"]["unreceived_overdue"]["rows"] == []
        assert gz["alert_details"]["unreceived_overdue"]["total"]["orders"] == 0

        # 再保存草稿 10 天但不确认：生效值仍为 30（草稿不等于生效）。
        status, data, _ = _http(
            env, "PUT", "/api/inbound/alert-config", token=admin_token,
            body={"warehouse_code": WH_A, "items": _alert_config_items({"unreceived_overdue": 10.0})},
        )
        assert status == 200 and data["ok"] is True, (status, data)
        sc = snapshots.connect(readonly=True, path=snapshots.snapshot_db_path())
        try:
            row = sc.execute(
                "SELECT threshold_value FROM dm_alert_active WHERE warehouse_code=? AND alert_key=?",
                (WH_A, "unreceived_overdue"),
            ).fetchone()
            assert row[0] == 30.0, row
        finally:
            sc.close()
        gz, _ = _board(env, "gz_user")
        alerts = _alert_by_key(gz)
        assert alerts["unreceived_overdue"]["threshold"] == 30.0, alerts["unreceived_overdue"]
        assert alerts["unreceived_overdue"]["count"] == 0
    finally:
        env.close()


def test_transit_unconfirmed_overdue_rows_echo_load_eta():
    """在途超期未确认明细行回显 load-eta：无 ETA 空串 → 写入后回显（次日 ETA 计入 kpi.tomorrow）→ 清空后空串。"""
    env = Env()
    try:
        today = NOW[:10]  # 2026-12-31，与 db.now_str 固定的当前时间同一天
        # 在 A 仓快照追加一条已装车、未到货、装载于 2026-12-20 08:00 的 3 箱车次：
        # 相对当前时间 2026-12-31 08:00 已等待 11 天 > 默认阈值 10 天，进入在途超期未确认明细。
        overdue_load = "LOAD-A-OLD1"
        sc = snapshots.connect(readonly=False, path=snapshots.snapshot_db_path())
        try:
            sc.executemany(
                "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, "
                "confirm_status, arrival_time, sku, qty, qty_received, snapshot_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(WH_A, overdue_load, "BOX-A-OLD%d" % i, "2026-12-20 08:00:00", "150****0099", "0", "",
                  "SKU-A", 4, 0, SNAP_NOW) for i in (1, 2, 3)],
            )
        finally:
            sc.close()

        # 总部确认 A 仓阈值后，广州用户的总览才会返回预警明细。
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=env.token("admin"),
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data["ok"] is True, (status, data)

        # 1) 未写 ETA：先读一次让总览结果进入进程内缓存；超期行 eta_date/eta_half 均为空串。
        board, raw = _board(env, "gz_user", anchor=today)
        assert board["as_of"] == NOW, board.get("as_of")
        alert = _alert_by_key(board)["transit_unconfirmed_overdue"]
        assert alert["count"] == 1 and alert["threshold"] == 10.0, alert
        rows = board["alert_details"]["transit_unconfirmed_overdue"]["rows"]
        assert len(rows) == 1, rows
        overdue_row = rows[0]
        assert overdue_row["warehouse_code"] == WH_A, overdue_row
        assert overdue_row["load_id"] == overdue_load, overdue_row
        assert overdue_row["load_time"] == "2026-12-20 08:00:00", overdue_row
        assert overdue_row["waited_days"] == 11, overdue_row
        assert overdue_row["eta_date"] == "" and overdue_row["eta_half"] == "", overdue_row
        assert board["kpi"]["tomorrow"]["eta_date"] == "2027-01-01", board["kpi"]["tomorrow"]
        assert board["kpi"]["tomorrow"]["loads"] == 0, board["kpi"]["tomorrow"]
        assert "LOAD-B1" not in raw.decode("utf-8")

        token = env.token("gz_user")

        # 2) 广州用户为该超期 load 写入非次日 ETA：缓存被清，超期明细行回显同样的日期/半区；
        #    该日期不是 2027-01-01，因此不改变 kpi.tomorrow。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": overdue_load,
                  "eta_date": "2027-01-02", "eta_half": "上午"},
        )
        assert status == 200 and data["ok"] is True, (status, data)
        board, _ = _board(env, "gz_user", anchor=today)
        rows = board["alert_details"]["transit_unconfirmed_overdue"]["rows"]
        assert len(rows) == 1, rows
        overdue_row = rows[0]
        assert overdue_row["load_id"] == overdue_load, overdue_row
        assert (overdue_row["eta_date"], overdue_row["eta_half"]) == ("2027-01-02", "上午"), overdue_row
        assert board["kpi"]["tomorrow"]["loads"] == 0, board["kpi"]["tomorrow"]
        assert board["kpi"]["tomorrow"]["boxes"] == 0, board["kpi"]["tomorrow"]

        # 3) 改写为次日 2027-01-01 下午：超期行回显更新，且该未到货车次计入 kpi.tomorrow。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": overdue_load,
                  "eta_date": "2027-01-01", "eta_half": "下午"},
        )
        assert status == 200 and data["ok"] is True, (status, data)
        board, _ = _board(env, "gz_user", anchor=today)
        rows = board["alert_details"]["transit_unconfirmed_overdue"]["rows"]
        assert len(rows) == 1, rows
        overdue_row = rows[0]
        assert overdue_row["load_id"] == overdue_load, overdue_row
        assert (overdue_row["eta_date"], overdue_row["eta_half"]) == ("2027-01-01", "下午"), overdue_row
        tomorrow = board["kpi"]["tomorrow"]
        assert tomorrow["eta_date"] == "2027-01-01", tomorrow
        assert tomorrow["loads"] == 1 and tomorrow["boxes"] == 3, tomorrow
        assert tomorrow["qty"] == 12.0 and tomorrow["amount"] == 1200.0, tomorrow

        # 4) 清空 ETA：缓存同样被清，超期行回显空串，kpi.tomorrow 不再计入该车次。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": overdue_load, "eta_date": "", "eta_half": ""},
        )
        assert status == 200 and data["ok"] is True and data["eta_date"] == "", (status, data)
        board, _ = _board(env, "gz_user", anchor=today)
        rows = board["alert_details"]["transit_unconfirmed_overdue"]["rows"]
        assert len(rows) == 1, rows
        overdue_row = rows[0]
        assert overdue_row["load_id"] == overdue_load, overdue_row
        assert overdue_row["eta_date"] == "" and overdue_row["eta_half"] == "", overdue_row
        tomorrow = board["kpi"]["tomorrow"]
        assert tomorrow["eta_date"] == "2027-01-01", tomorrow
        assert tomorrow["loads"] == 0 and tomorrow["boxes"] == 0, tomorrow
        assert tomorrow["qty"] == 0.0 and tomorrow["amount"] == 0.0, tomorrow
        assert _eta_rows(env, WH_A) == []
    finally:
        env.close()


def test_load_eta_old_load_requires_confirmed_and_enabled_overdue_threshold():
    """（d）+ stale 契约：未确认/未启用超期阈值的旧车次不可写；确认启用后可写；
    已存在 ETA 但当前不可见时非空改写拒绝、清空仍按真实删除处理。"""
    env = Env()
    try:
        old_load = "LOAD-A-OLD1"
        sc = snapshots.connect(readonly=False, path=snapshots.snapshot_db_path())
        try:
            sc.execute(
                "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, "
                "confirm_status, arrival_time, sku, qty, qty_received, snapshot_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (WH_A, old_load, "BOX-A-OLD1", "2026-12-20 08:00:00", "150****0099", "0", "",
                 "SKU-A", 4, 0, SNAP_NOW),
            )
        finally:
            sc.close()
        token = env.token("gz_user")
        body = {"warehouse_code": WH_A, "load_id": old_load, "eta_date": "2027-01-02", "eta_half": "上午"}
        version0 = _data_version(env)
        audit0 = len(_audit_rows(env))
        # 未确认仓：超期阈值未启用 → 404，不落库/不写审计/不推进版本。
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=body)
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit0
        assert _data_version(env) == version0

        # 管理员确认 A 仓默认阈值（transit_unconfirmed_overdue 默认 10 天且启用）后，旧车次可写。
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=env.token("admin"),
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data["ok"] is True, (status, data)
        status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=body)
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_A, "load_id": old_load,
            "eta_date": "2027-01-02", "eta_half": "上午",
        }, (status, data)
        rows = _eta_rows(env, WH_A)
        assert len(rows) == 1 and rows[0]["load_id"] == old_load and rows[0]["updated_by"] == "gz_user"

        # 已确认仓把在途超期阈值设为“未启用”并重新确认：历史车次不可写，stale 行不能被非空改写。
        items = _alert_config_items()
        for item in items:
            if item["key"] == "transit_unconfirmed_overdue":
                item["enabled"] = False
        status, data, _ = _http(
            env, "PUT", "/api/inbound/alert-config", token=env.token("admin"),
            body={"warehouse_code": WH_A, "items": items},
        )
        assert status == 200, (status, data)
        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=env.token("admin"),
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data["ok"] is True, (status, data)
        audit_before = len(_audit_rows(env))
        version_before = _data_version(env)
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body=dict(body, eta_date="2027-01-03", eta_half="下午"),
        )
        assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (status, data)
        rows = _eta_rows(env, WH_A)
        assert len(rows) == 1, rows
        assert (rows[0]["load_id"], rows[0]["eta_date"], rows[0]["eta_half"], rows[0]["updated_by"]) == (
            old_load, "2027-01-02", "上午", "gz_user"), dict(rows[0])
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before

        # 清空 stale 行仍允许真实删除：删行、清缓存并写审计、推进版本。
        status, data, _ = _http(
            env, "POST", "/api/inbound/load-eta", token=token,
            body={"warehouse_code": WH_A, "load_id": old_load, "eta_date": "", "eta_half": ""},
        )
        assert status == 200 and data == {
            "ok": True, "warehouse_code": WH_A, "load_id": old_load, "eta_date": "", "eta_half": "",
        }, (status, data)
        assert _eta_rows(env, WH_A) == []
        assert len(_audit_rows(env)) == audit_before + 1
        assert _data_version(env) == version_before + 1
        last = _audit_rows(env, "inbound.load_eta.set")[-1]
        assert last["target"] == "入库预计到货时间 · %s" % old_load
        assert json.loads(last["detail"]) == {
            "warehouse_code": WH_A, "load_id": old_load, "eta_date": "", "eta_half": "",
        }
    finally:
        env.close()


def test_arrived_single_box_and_nonexistent_load_eta_rejected():
    """（e）+（g）：已到货（含同车部分到货）、真正单箱（无 load_id）、不存在/空 load_id 均不能写 ETA。"""
    env = Env()
    try:
        box_sql = (
            "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, "
            "confirm_status, arrival_time, sku, qty, qty_received, snapshot_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)"
        )
        sc = snapshots.connect(readonly=False, path=snapshots.snapshot_db_path())
        try:
            # load_time 在近 3 日在途窗口内，但已到货 → 拒绝。
            sc.execute(box_sql, (
                WH_A, "LOAD-A-ARR1", "BOX-A-ARR1", "2026-12-30 09:00:00", "150****0098", "1",
                "2026-12-30 12:00:00", "SKU-A", 10, 0, SNAP_NOW,
            ))
            # 同一装载单两箱：一箱未到、一箱已到 → 聚合最早到货时间非空 → 拒绝。
            sc.execute(box_sql, (
                WH_A, "LOAD-A-PARTARR", "BOX-A-PA1", "2026-12-30 09:00:00", "150****0097", "0",
                "", "SKU-A", 10, 0, SNAP_NOW,
            ))
            sc.execute(box_sql, (
                WH_A, "LOAD-A-PARTARR", "BOX-A-PA2", "2026-12-30 09:05:00", "150****0097", "1",
                "2026-12-31 07:00:00", "SKU-A", 10, 0, SNAP_NOW,
            ))
            # 真正单箱：无 load_id 的箱行，不是装载单。
            sc.execute(box_sql, (
                WH_A, "", "BOX-A-SINGLE", "2026-12-30 09:00:00", "150****0096", "0",
                "", "SKU-A", 1, 0, SNAP_NOW,
            ))
        finally:
            sc.close()
        token = env.token("gz_user")

        def _body(load_id):
            return {"warehouse_code": WH_A, "load_id": load_id, "eta_date": "2027-01-01", "eta_half": "上午"}

        version_before = _data_version(env)
        audit_before = len(_audit_rows(env))
        for load_id, label in (
            ("LOAD-A-ARR1", "已到货"),
            ("LOAD-A-PARTARR", "同车部分已到货"),
            ("BOX-A-SINGLE", "单箱箱号不是装载单"),
            ("LOAD-A-NOPE", "真正不存在"),
        ):
            status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=_body(load_id))
            assert status == 404 and data == {"error": "该仓库当前入库看板上没有这个装载单"}, (label, status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before

        # 空/空白 load_id：格式校验直接 400；单箱行无法用空 load_id 写 ETA。
        for bad in ("", "   "):
            status, data, _ = _http(env, "POST", "/api/inbound/load-eta", token=token, body=_body(bad))
            assert status == 400 and data == {"error": "缺少仓库或装载号"}, (bad, status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before

        # 清空这些不可见/不存在的 load：均幂等 200，不写审计、不推进版本。
        for load_id in ("BOX-A-SINGLE", "LOAD-A-ARR1", "LOAD-A-PARTARR", "LOAD-A-NOPE"):
            status, data, _ = _http(
                env, "POST", "/api/inbound/load-eta", token=token,
                body={"warehouse_code": WH_A, "load_id": load_id, "eta_date": "", "eta_half": ""},
            )
            assert status == 200 and data == {
                "ok": True, "warehouse_code": WH_A, "load_id": load_id, "eta_date": "", "eta_half": "",
            }, (load_id, status, data)
        assert _eta_rows(env) == []
        assert len(_audit_rows(env)) == audit_before
        assert _data_version(env) == version_before
    finally:
        env.close()


def test_eta_load_visibility_direct_anchor_now_and_snapshot_missing():
    """领域校验函数直测：近 3 日在途、anchor/now 跨日按 anchor 23:59:59、缺快照/无快照仓/空 load 返回 False。"""
    env = Env()
    try:
        old_load = "LOAD-A-OLD2"
        sc = snapshots.connect(readonly=False, path=snapshots.snapshot_db_path())
        try:
            sc.execute(
                "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, "
                "confirm_status, arrival_time, sku, qty, qty_received, snapshot_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (WH_A, old_load, "BOX-A-OLD2", "2026-12-21 20:00:00", "150****0095", "0", "",
                 "SKU-A", 4, 0, SNAP_NOW),
            )
        finally:
            sc.close()

        # 默认参数（db.today_str=12-31 / db.now_str=12-31 08:00）：近期在途 LOAD-A1 可见。
        assert inbound_board.is_eta_load_visible(env.conn, WH_A, "LOAD-A1") is True
        # 近 3 日在途窗口：anchor=12-21 时 12-19..12-21 包含 12-21，无需确认阈值即可见。
        assert inbound_board.is_eta_load_visible(
            env.conn, WH_A, old_load, anchor="2026-12-21", now="2026-12-25 00:00:00") is True
        # 未确认仓：超过在途窗口的历史车次不可见。
        assert inbound_board.is_eta_load_visible(
            env.conn, WH_A, old_load, anchor="2026-12-31", now="2026-12-31 08:00:00") is False

        status, data, _ = _http(
            env, "POST", "/api/inbound/alert-config/confirm", token=env.token("admin"),
            body={"warehouse_code": WH_A}, headers={"X-Warehouse-Code": WH_A},
        )
        assert status == 200 and data["ok"] is True, (status, data)
        # 已确认默认阈值 10 天：12-21 20:00 到 12-31 08:00 仅 9 天 12 小时，不 > 10 天 → 不可见。
        assert inbound_board.is_eta_load_visible(
            env.conn, WH_A, old_load, anchor="2026-12-31", now="2026-12-31 08:00:00") is False
        # anchor 与 now 不同日：按 anchor 23:59:59 比较；12-31 23:59:59 已等 10 天 3:59:59 > 10 天 → 可见。
        assert inbound_board.is_eta_load_visible(
            env.conn, WH_A, old_load, anchor="2026-12-31", now="2027-01-05 12:00:00") is True
        # 同一 now 但 anchor=12-30：按 12-30 23:59:59 比较，仅 9 天 3:59:59，不 > 10 天 → 不可见。
        assert inbound_board.is_eta_load_visible(
            env.conn, WH_A, old_load, anchor="2026-12-30", now="2027-01-05 12:00:00") is False

        # 无快照仓 / 快照库缺失 / 空 load / 单箱空 load_id：一律 False。
        assert inbound_board.is_eta_load_visible(env.conn, WH_A2, "LOAD-A1") is False
        assert inbound_board.is_eta_load_visible(
            env.conn, WH_A, "LOAD-A1", snapshot_path=os.path.join(env.tmp, "missing.db")) is False
        assert inbound_board.is_eta_load_visible(env.conn, WH_A, "") is False
        assert inbound_board.is_eta_load_visible(env.conn, WH_A, "   ") is False
        assert inbound_board.is_eta_load_visible(env.conn, WH_A, "BOX-A-SINGLE") is False
    finally:
        env.close()


def _main():
    tests = [
        test_unauthenticated_requests_rejected,
        test_user_without_inbound_permission_rejected,
        test_write_requires_dashboard_client_header,
        test_board_scope_by_branch_multi_warehouse_hq_and_header,
        test_board_rejects_invalid_date_query,
        test_load_eta_cross_warehouse_write_and_clear_denied,
        test_load_eta_upsert_clear_audit_and_new_contract_for_unknown_load,
        test_load_eta_validation_errors_leave_database_untouched,
        test_board_reflects_load_eta_and_cache_invalidation,
        test_alert_confirm_gates_board_alerts_and_keeps_scope,
        test_alert_config_requires_users_manage_and_draft_only_affects_board_after_confirm,
        test_transit_unconfirmed_overdue_rows_echo_load_eta,
        test_load_eta_old_load_requires_confirmed_and_enabled_overdue_threshold,
        test_arrived_single_box_and_nonexistent_load_eta_rejected,
        test_eta_load_visibility_direct_anchor_now_and_snapshot_missing,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL %s: %s" % (fn.__name__, exc))
            traceback.print_exc()
        else:
            print("PASS %s" % fn.__name__)
    print("---- %d passed, %d failed (total %d) ----" % (len(tests) - failed, failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
