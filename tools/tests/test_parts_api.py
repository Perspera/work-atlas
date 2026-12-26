# -*- coding: utf-8 -*-
"""备件主数据接口端到端测试（隔离实例，不碰 data/dashboard.db）。

做法同 test_screen_api.py：sqlite backup 复制库到 .scratch/，改写 backend.paths，
本进程内起 127.0.0.1 临时实例，走 HTTP 校验
GET /api/parts、POST /api/parts/import（上传 xlsx）。
"""
import io
import json
import os
import shutil
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

import openpyxl  # noqa: E402

REAL_DB = os.path.join(BASE, "data", "dashboard.db")
SCRATCH = os.path.join(BASE, ".scratch")
PID = os.getpid()
DB_COPY = os.path.join(SCRATCH, "test_parts_api_%d.db" % PID)
DATA_COPY = os.path.join(SCRATCH, "test_parts_api_%d" % PID)

failures = []
checked = 0


def check(name, ok, detail=""):
    global checked
    checked += 1
    print(("[OK]   " if ok else "[FAIL] ") + name + (("  <" + str(detail) + ">") if detail and not ok else ""))
    if not ok:
        failures.append(name)


def free_port():
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def wait_port(port, timeout=60.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def cleanup():
    for path in (DB_COPY, DB_COPY + "-wal", DB_COPY + "-shm"):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
    shutil.rmtree(DATA_COPY, ignore_errors=True)


def build_xlsx():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["备件编码", "备件名称", "调拨价"])
    sheet.append(["API-SKU-1", "接口测试备件 1", 9.5])
    sheet.append(["API-SKU-2", "接口测试备件 2", 0])
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def main():
    if not os.path.isfile(REAL_DB):
        check("找到 data/dashboard.db", False)
        return 1
    os.makedirs(SCRATCH, exist_ok=True)
    cleanup()

    src = sqlite3.connect(REAL_DB, timeout=20)
    dst = sqlite3.connect(DB_COPY)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()

    from backend import paths

    paths.DATA_DIR = DATA_COPY
    paths.DB_PATH = DB_COPY
    paths.LOG_PATH = os.path.join(DATA_COPY, "server.log")
    paths.BACKUP_DIR = os.path.join(DATA_COPY, "backup")
    paths.SOURCE_ARCHIVE_DIR = os.path.join(DATA_COPY, "source_archive")
    paths.OUTBOUND_ARCHIVE_DIR = os.path.join(DATA_COPY, "outbound_archive")
    os.makedirs(DATA_COPY, exist_ok=True)

    import backend.server as server
    from backend.core import auth

    server.scanner_loop = lambda: time.sleep(86400)
    port = free_port()
    base = "http://127.0.0.1:%d" % port
    threading.Thread(
        target=lambda: server.main(["--port", str(port), "--bind", "127.0.0.1"]), daemon=True
    ).start()
    if not wait_port(port):
        check("隔离实例启动", False)
        cleanup()
        return 1

    def direct_conn():
        conn = sqlite3.connect(DB_COPY, timeout=20)
        conn.row_factory = sqlite3.Row
        return conn

    conn = direct_conn()
    # 让未匹配统计有数据：放一条假单据行
    conn.execute(
        "INSERT INTO inbound_lines(recv_no, part_code, recv_person, recv_time, recv_date, line_key)"
        " VALUES('T-1','API-SKU-1','测试人','2026-11-18 09:00:00','2026-11-18','test-parts-1')"
    )
    conn.execute(
        "INSERT INTO inbound_lines(recv_no, part_code, recv_person, recv_time, recv_date, line_key)"
        " VALUES('T-2','NO-SUCH-SKU','测试人','2026-11-18 09:05:00','2026-11-18','test-parts-2')"
    )
    conn.commit()
    admin = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()
    if not admin:
        conn.close()
        check("库里存在 admin", False)
        cleanup()
        return 1
    conn.execute("UPDATE users SET must_change_pwd=0, pwd_is_default=0 WHERE id=?", (admin["id"],))
    token = auth.create_session(conn, admin["id"], "127.0.0.1", "test_parts_api", 2)
    conn.commit()
    conn.close()

    auth_holder = {"token": token}

    def call(method, path, body=None, raw=None, headers=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/octet-stream" if raw is not None else "application/json")
        req.add_header("X-Dashboard-Client", "1")
        if auth_holder["token"]:
            req.add_header("Cookie", "dash_session=" + auth_holder["token"])
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    # 1) 概况：空主数据 + 未匹配统计
    conn = direct_conn()
    expected_parts = conn.execute(
        "SELECT COUNT(DISTINCT TRIM(part_code)) FROM inbound_lines"
    ).fetchone()[0]
    conn.execute("DELETE FROM part_master")
    conn.commit()
    conn.close()

    status, body = call("GET", "/api/parts")
    check("GET /api/parts 200", status == 200, status)
    check("初始 SKU 数为 0", body.get("total_skus") == 0, body.get("total_skus"))
    check("单据里识别出全部备件", body.get("report_parts") == expected_parts, body.get("report_parts"))
    check("未匹配 = 单据备件数", body.get("unmatched_parts") == expected_parts, body.get("unmatched_parts"))
    check("未匹配明细带行数", any(r.get("lines") for r in (body.get("unmatched_rows") or [])), body.get("unmatched_rows"))
    check("未导入时 state 为 idle", (body.get("import") or {}).get("state") in ("idle", "done"), body.get("import"))

    # 2) 上传 xlsx（后台线程），轮询到 done
    xlsx = build_xlsx()
    status, body = call("POST", "/api/parts/import", raw=xlsx, headers={"X-Filename": "parts-test.xlsx"})
    check("POST /api/parts/import 200", status == 200, status)
    check("返回 started", body.get("ok") is True and (body.get("started") is True or (body.get("status") or {}).get("state") in ("running", "done")), body)
    state = body.get("status") or {}
    deadline = time.time() + 90
    while time.time() < deadline:
        # 已移除独立的 /api/parts/import/status，改为轮询 /api/parts 的 import 字段
        st, payload = call("GET", "/api/parts")
        if st != 200:
            check("轮询状态接口 200", False, st)
            break
        state = payload.get("import") or {}
        if state.get("state") in ("done", "error"):
            break
        time.sleep(0.5)
    check("导入完成", state.get("state") == "done", state)
    check("导入 2 个 SKU", state.get("imported") == 2, state)

    # 3) 概况反映导入结果
    status, body = call("GET", "/api/parts")
    check("SKU 总数更新为 2", body.get("total_skus") == 2, body.get("total_skus"))
    check("有价 SKU 为 1", body.get("priced_skus") == 1, body.get("priced_skus"))
    check("零价 SKU 为 1", body.get("zero_price_skus") == 1, body.get("zero_price_skus"))
    check("匹配到 1 个单据备件", body.get("matched_parts") == 1, body.get("matched_parts"))
    check("未匹配 = 总数 - 1", body.get("unmatched_parts") == expected_parts - 1, body.get("unmatched_parts"))
    check("最近导入时间已填", bool(body.get("updated_at")), body.get("updated_at"))

    # 4) 非法上传
    status, body = call("POST", "/api/parts/import", raw=b"not a xlsx")
    check("非 xlsx 上传被拒", status == 400, (status, body))

    # 5) 未登录不可读
    saved = auth_holder["token"]
    auth_holder["token"] = ""
    try:
        status, _ = call("GET", "/api/parts")
        check("未登录读取 401/403", status in (401, 403), status)
    finally:
        auth_holder["token"] = saved

    conn = direct_conn()
    rows = {r["sku"]: r["price"] for r in conn.execute("SELECT sku, price FROM part_master")}
    conn.close()
    check("调拨价落库", rows.get("API-SKU-1") == 9.5, rows)
    check("零价保留", rows.get("API-SKU-2") == 0.0, rows)

    cleanup()
    if failures:
        print("\n失败 %d 项：%s" % (len(failures), "、".join(failures)))
        sys.stdout.flush()
        return 1
    print("\n全部通过（%d 项）。" % checked)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
