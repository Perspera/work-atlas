# -*- coding: utf-8 -*-
"""S1/S2 性能改造回归：gzip、静态内存缓存、/api/bootstrap 聚合、TEMP VIEW 同范围零 DDL。"""
import gzip
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import runtime  # noqa: E402
from backend import server  # noqa: E402
from backend.core import db, warehouses  # noqa: E402


def _request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=payload, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read()
    out = (resp.status, dict(resp.getheaders()), raw)
    conn.close()
    return out


def test_scope_view_reuse_no_ddl():
    work = tempfile.mkdtemp(prefix="wa_scope_ddl_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        conn = db.init_db()
        user = {"id": 1}
        warehouses.install_codes_scope(conn, ["WMWHSE1"], tables=warehouses.READ_SCOPE_TABLES)
        stmts = []
        conn.set_trace_callback(stmts.append)
        warehouses.install_codes_scope(conn, ["WMWHSE1"], tables=warehouses.READ_SCOPE_TABLES)
        conn.set_trace_callback(None)
        ddl = [s for s in stmts if "DROP VIEW" in s.upper() or "CREATE TEMP VIEW" in s.upper()]
        # 第二次同范围调用不产生任何视图 DDL
        assert not ddl, ddl
        # 范围变化时才重建
        warehouses.install_codes_scope(conn, ["WMWHSE2"], tables=warehouses.READ_SCOPE_TABLES)
        view = conn.execute(
            "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='ship_lines'"
        ).fetchone()
        assert view and "WMWHSE2" in view[0], view
        warehouses.clear_session_scope(conn)
    finally:
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        if conn is not None:
            conn.close()
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(work, ignore_errors=True)


def test_http_gzip_bootstrap_and_static_cache():
    work = tempfile.mkdtemp(prefix="wa_http_perf_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    old_log = runtime.LOG_PATH
    srv = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        db.init_db()
        runtime.LOG_PATH = os.path.join(work, "server.log")
        server.CONFIG["site_title"] = "性能测试看板"
        srv = server.DashboardHTTPServer(("127.0.0.1", 0), server.Handler)
        srv.daemon_threads = True
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        # 未初始化：bootstrap 只返回 me
        status, _headers, raw = _request(port, "GET", "/api/bootstrap?page=overview")
        assert status == 200
        data = json.loads(raw)
        assert data["me"]["setup"] is True and data["meta"] is None and data["page"] is None

        # 初始化管理员
        status, headers, raw = _request(
            port, "POST", "/api/setup",
            {"username": "perfadmin", "password": "Adm1n@pass99", "display_name": "管理员"},
        )
        assert status == 200, (status, raw[:200])
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        assert cookie.startswith("dash_session="), headers
        # 首次初始化口令必须先改密，否则 bootstrap 只返回 me（与 /api/me 428 行为一致）
        status, _headers, raw = _request(
            port, "POST", "/api/change-password",
            {"old_password": "Adm1n@pass99", "new_password": "NewAdm1n@pass99"},
            headers={"Cookie": cookie, "X-Dashboard-Client": "1"},
        )
        assert status == 200, (status, raw[:200])

        # 登录后 bootstrap 一次返回 me + meta + page 布局
        status, headers, raw = _request(
            port, "GET", "/api/bootstrap?page=overview",
            headers={"Cookie": cookie, "Accept-Encoding": "gzip"},
        )
        assert status == 200, raw[:200]
        if headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        data = json.loads(raw)
        assert data["me"]["authenticated"] is True
        assert data["meta"] and "biz_dates" in data["meta"]
        assert data["page"] and data["page"]["key"] == "overview" and "layout" in data["page"]
        assert "warehouses" in data["meta"] and "permissions" in data["meta"]

        # 大 JSON 响应带 gzip；小响应不强压
        status, headers, raw = _request(
            port, "GET", "/api/meta",
            headers={"Cookie": cookie, "Accept-Encoding": "gzip"},
        )
        assert status == 200
        assert headers.get("Content-Encoding") == "gzip", headers
        assert "Vary" in headers
        payload = json.loads(gzip.decompress(raw))
        assert payload["site_title"] == "性能测试看板"

        # 静态资源走内存缓存 + 预压缩 gzip，ETag 304 仍生效（带 hash 的构建产物）
        assets_dir = os.path.join(runtime.WEB_DIR, "assets")
        asset = next(
            name for name in sorted(os.listdir(assets_dir))
            if name.endswith(".js") and "-" in name and os.path.getsize(os.path.join(assets_dir, name)) > 2048
        )
        static_path = "/assets/" + asset
        status, headers, raw = _request(
            port, "GET", static_path, headers={"Accept-Encoding": "gzip"}
        )
        assert status == 200 and headers.get("ETag")
        assert headers.get("Content-Encoding") == "gzip", headers
        assert gzip.decompress(raw)[:1] != b"", headers
        etag = headers["ETag"]
        status2, headers2, raw2 = _request(
            port, "GET", static_path, headers={"Accept-Encoding": "gzip", "If-None-Match": etag}
        )
        assert status2 == 304 and raw2 == b"", (status2, raw2[:50])
    finally:
        runtime.LOG_PATH = old_log
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(db._local, "conn", None) is not None:
                db._local.conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    test_scope_view_reuse_no_ddl()
    test_http_gzip_bootstrap_and_static_cache()
    print("test_perf_http: passed")
