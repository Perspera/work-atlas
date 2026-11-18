# -*- coding: utf-8 -*-
"""人工作业量首屏耗时实测（隔离实例，不碰 data/dashboard.db）。

不随 `run_all.py` 自动跑（文件名不以 test_ 开头，避免在忙碌机器上误报），需要时手动执行：
    python tools/tests/perf_labor_http.py

做法：用 sqlite backup 复制一份库到 .scratch/，改写 backend.paths 后在本进程内起一个
127.0.0.1 临时实例，按前端真实请求顺序计时：
  GET /api/pages/labor → GET /api/labor → 页面上 11 个组件的 POST /api/widget
再重复一轮看 30 秒缓存命中的效果，最后测汇总页。

阈值（与 P4 验收口径一致）：
  /api/labor 冷 < 400ms、命中 < 60ms
  11 个组件冷启合计 < 1500ms、命中合计 < 300ms
  周汇总命中 < 60ms
"""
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

REAL_DB = os.path.join(BASE, "data", "dashboard.db")
SCRATCH = os.path.join(BASE, ".scratch")
DB_COPY = os.path.join(SCRATCH, "perf_labor_http_%d.db" % os.getpid())
DATA_COPY = os.path.join(SCRATCH, "perf_labor_http_%d" % os.getpid())

failures = []


def check(name, ok, detail=""):
    print(("OK   " if ok else "FAIL ") + name + (("  <" + str(detail) + ">") if not ok else ""))
    if not ok:
        failures.append(name)


def free_port():
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def cleanup():
    for path in (DB_COPY, DB_COPY + "-wal", DB_COPY + "-shm"):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
    shutil.rmtree(DATA_COPY, ignore_errors=True)


def main():
    if not os.path.isfile(REAL_DB):
        print("FAIL 找不到 data/dashboard.db")
        return 1
    os.makedirs(SCRATCH, exist_ok=True)
    cleanup()
    src = sqlite3.connect(REAL_DB, timeout=20)
    dst = sqlite3.connect(DB_COPY)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    os.makedirs(DATA_COPY, exist_ok=True)

    from backend import paths

    paths.DATA_DIR = DATA_COPY
    paths.DB_PATH = DB_COPY
    paths.LOG_PATH = os.path.join(DATA_COPY, "server.log")
    paths.BACKUP_DIR = os.path.join(DATA_COPY, "backup")
    paths.SOURCE_ARCHIVE_DIR = os.path.join(DATA_COPY, "source_archive")
    paths.OUTBOUND_ARCHIVE_DIR = os.path.join(DATA_COPY, "outbound_archive")

    import backend.server as server
    from backend.core import auth

    # 关掉扫描线程，避免验证期间后台归档写库把缓存版本号顶掉。
    server.scanner_loop = lambda: time.sleep(86400)
    port = free_port()
    base = "http://127.0.0.1:%d" % port
    threading.Thread(
        target=lambda: server.main(["--port", str(port), "--bind", "127.0.0.1"]), daemon=True
    ).start()
    end = time.time() + 60
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                break
        except OSError:
            time.sleep(0.2)
    else:
        print("FAIL 隔离实例未启动")
        return 1

    conn = sqlite3.connect(DB_COPY, timeout=20)
    conn.row_factory = sqlite3.Row
    admin = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()
    if not admin:
        conn.close()
        print("FAIL 库里没有 admin 账号")
        return 1
    conn.execute("UPDATE users SET must_change_pwd=0, pwd_is_default=0 WHERE id=?", (admin["id"],))
    token = auth.create_session(conn, admin["id"], "127.0.0.1", "perf_labor_http", 2)
    conn.commit()
    row = conn.execute(
        "SELECT layout_json FROM dashboards WHERE page_key='labor' AND owner_user_id IS NULL"
    ).fetchone()
    conn.close()
    if not row:
        print("FAIL 库里没有 labor 页面看板")
        return 1
    widgets = json.loads(row["layout_json"]).get("widgets") or []
    print("labor 页面组件数：%d" % len(widgets))

    def call(method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Dashboard-Client", "1")
        req.add_header("Cookie", "dash_session=" + token)
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def timed(method, path, body=None):
        t0 = time.perf_counter()
        st, data = call(method, path, body)
        return (time.perf_counter() - t0) * 1000.0, st, data

    d0, st, _page = timed("GET", "/api/pages/labor")
    check("GET /api/pages/labor 200", st == 200, st)
    d1, st, labor = timed("GET", "/api/labor")
    check("GET /api/labor 200", st == 200, labor if st != 200 else "")
    date = labor.get("date")
    check("取到业务日期", bool(date), date)
    check("人员明细非空", len(labor.get("rows") or []) > 0, len(labor.get("rows") or []))
    print("  /api/labor 冷启 %.0fms" % d1)
    check("/api/labor 冷启 < 400ms", d1 < 400, "%.0fms" % d1)

    def run_widgets():
        total = 0.0
        lines = []
        for widget in widgets:
            body = {
                "widget_type": widget.get("type"),
                "id": widget.get("id"),
                "spec": widget.get("spec") or {},
                "date": date,
                "mode": "live",
            }
            dt, st, data = timed("POST", "/api/widget", body)
            if st != 200:
                print("   组件 %s 失败：%s %s" % (widget.get("id"), st, str(data)[:200]))
            total += dt
            lines.append((widget.get("id"), widget.get("type"), round(dt)))
        return total, lines

    cold_total, cold_lines = run_widgets()
    print("  11 个组件冷启合计 %.0fms" % cold_total)
    for wid, wtype, dt in cold_lines:
        print("    %-26s %-8s %5dms" % (str(wid), wtype, dt))
    check("组件冷启合计 < 1500ms", cold_total < 1500, "%.0fms" % cold_total)

    hot_total, _ = run_widgets()
    print("  11 个组件命中缓存合计 %.0fms" % hot_total)
    check("组件命中合计 < 300ms", hot_total < 300, "%.0fms" % hot_total)

    d2, _st, labor2 = timed("GET", "/api/labor")
    print("  /api/labor 命中 %.0fms" % d2)
    check("/api/labor 命中 < 60ms", d2 < 60, "%.0fms" % d2)
    check("命中返回同一业务日", labor2.get("date") == date, labor2.get("date"))

    d3, st, summ = timed("GET", "/api/labor/summary?period=week")
    check("GET /api/labor/summary 200", st == 200, summ if st != 200 else "")
    print("  周汇总冷启 %.0fms" % d3)
    d4, _st, _summ2 = timed("GET", "/api/labor/summary?period=week")
    print("  周汇总命中 %.0fms" % d4)
    check("周汇总命中 < 60ms", d4 < 60, "%.0fms" % d4)

    print("")
    if failures:
        print("FAILURES: %d -> %s" % (len(failures), failures))
        return 1
    print("人工作业量耗时实测全部达标")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        code = 1
    finally:
        cleanup()
    sys.stdout.flush()
    os._exit(code)
