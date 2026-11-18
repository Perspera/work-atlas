# -*- coding: utf-8 -*-
"""大屏配置接口端到端测试（隔离实例，不碰 data/dashboard.db）。

做法：用 sqlite backup 复制一份库到 .scratch/，改写 backend.paths 后在本进程内起
一个 127.0.0.1 的临时实例，直接走 HTTP 校验 /api/screen、/api/screen/data、/api/boards。

覆盖：
- GET /api/screen：配置归一为 v2，catalog 覆盖库里所有公共看板（含 progress/volume/trend）
- PUT /api/screen：未知 id 丢弃、停留秒/音量/音色 clamp、隐藏组件按当前布局裁剪、旧 sound 字段兼容
- GET /api/screen/data：顺序、每页 dwell、hidden 过滤、refresh_seconds/show_*/audio 下发
- GET /api/boards：screen v2 + screen_catalog
- 旧格式（items 为字符串数组）读时自动升级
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
DB_COPY = os.path.join(SCRATCH, "test_screen_api_%d.db" % os.getpid())
DATA_COPY = os.path.join(SCRATCH, "test_screen_api_%d" % os.getpid())

failures = []
checked = 0


def check(name, ok, detail=""):
    global checked
    checked += 1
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
    try:
        if os.path.isdir(DATA_COPY):
            shutil.rmtree(DATA_COPY, ignore_errors=True)
    except OSError:
        pass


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
    token = auth.create_session(conn, admin["id"], "127.0.0.1", "test_screen_api", 2)
    conn.commit()
    conn.close()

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

    # 1) GET /api/screen
    st, body = call("GET", "/api/screen")
    check("GET /api/screen 200", st == 200, st)
    cfg = body.get("config") or {}
    catalog = body.get("catalog") or []
    check("配置为 v2", cfg.get("version") == 2, cfg)
    check("items 是对象数组", all(isinstance(i, dict) and "id" in i for i in (cfg.get("items") or [])), cfg.get("items"))
    ids = [c.get("id") for c in catalog]
    check("catalog 含 overview/progress/volume/trend", all(x in ids for x in ("overview", "progress", "volume", "trend")), ids)
    check("catalog 含公共专题 dash:*", any(str(i).startswith("dash:") for i in ids), ids)
    check("catalog 带 can_config", body.get("can_config") is True, body.get("can_config"))
    volume = next((c for c in catalog if c.get("id") == "volume"), None)
    check("catalog 项含组件清单", bool(volume and volume.get("widgets")), volume)
    check(
        "catalog 组件字段齐全",
        bool(volume and all({"id", "title", "type"} <= set(w) for w in volume["widgets"])),
        volume,
    )

    # 2) PUT /api/screen
    labor = next((c for c in catalog if c.get("id") == "labor"), None)
    hide_id = ((labor or {}).get("widgets") or [{}])[0].get("id")
    payload = {
        "version": 2,
        "items": [
            {"id": "volume", "dwell": 8, "hidden": [], "period": "month", "offset": -1},
            {"id": "no-such-page", "dwell": 5, "hidden": []},
            {"id": "overview", "dwell": None, "hidden": []},
            {"id": "labor", "dwell": 9999, "hidden": [hide_id, "no-such-widget"],
             "period": "year", "offset": 3},
        ],
        "interval": 20,
        "refresh_seconds": 45,
        "show_title": True,
        "show_clock": False,
        "show_banner": False,
        "sound": True,
        "audio": {
            "mode": "both",
            "triggers": ["overdue_new", "overdue_repeat"],
            "beep": {"tone": 12345, "times": 9, "volume": 0.5, "duration_ms": 300, "gap_ms": 150},
            "speak": {"rate": 1.3, "volume": 0.7, "routes": False, "max_chars": 120},
            "min_gap_seconds": 10,
            "repeat_seconds": 120,
        },
    }
    st, body = call("PUT", "/api/screen", payload)
    check("PUT /api/screen 200", st == 200, body if st != 200 else "")
    saved = body.get("config") or {}
    items = saved.get("items") or []
    check("未知页面被丢弃", [i.get("id") for i in items] == ["volume", "overview", "labor"], [i.get("id") for i in items])
    if len(items) >= 3:
        check("每页停留保留", items[0].get("dwell") == 8, items[0])
        check("留空跟随全局", items[1].get("dwell") is None, items[1])
        check("停留上限 600", items[2].get("dwell") == 600, items[2])
        check("隐藏组件按布局裁剪", items[2].get("hidden") == [hide_id], items[2].get("hidden"))
        check("保存每页汇总周期",
              items[0].get("period") == "month" and items[0].get("offset") == -1, items[0])
        check("非法周期保存为 null", items[2].get("period") is None, items[2].get("period"))
    check("刷新秒数保留", saved.get("refresh_seconds") == 45, saved.get("refresh_seconds"))
    check("显示时钟可关", saved.get("show_clock") is False, saved.get("show_clock"))
    audio = saved.get("audio") or {}
    check("声音模式保留", audio.get("mode") == "both", audio.get("mode"))
    check("音色回退默认", (audio.get("beep") or {}).get("tone") == 880, audio.get("beep"))
    check("连响次数上限 5", (audio.get("beep") or {}).get("times") == 5, audio.get("beep"))
    check("触发条件过滤枚举", audio.get("triggers") == ["overdue_new", "overdue_repeat"], audio.get("triggers"))

    # 3) GET /api/screen/data
    st, data = call("GET", "/api/screen/data")
    check("GET /api/screen/data 200", st == 200, data if st != 200 else "")
    data_items = data.get("items") or []
    check("数据页顺序与配置一致", [i.get("id") for i in data_items] == ["volume", "overview", "labor"], [i.get("id") for i in data_items])
    if len(data_items) >= 3:
        check("下发每页停留", data_items[0].get("dwell") == 8, data_items[0].get("dwell"))
        wid = [w.get("id") for w in (data_items[2].get("layout") or {}).get("widgets") or []]
        check("隐藏组件已过滤", hide_id not in wid and len(wid) > 0, wid)
        check("下发隐藏清单", data_items[2].get("hidden") == [hide_id], data_items[2].get("hidden"))
        check("未隐藏页布局完整", len((data_items[1].get("layout") or {}).get("widgets") or []) > 0, data_items[1])
        check("下发每页汇总周期",
              data_items[0].get("period") == "month" and data_items[0].get("offset") == -1,
              (data_items[0].get("period"), data_items[0].get("offset")))
    check("下发刷新秒数", data.get("refresh_seconds") == 45, data.get("refresh_seconds"))
    check("下发声音配置", (data.get("audio") or {}).get("mode") == "both", data.get("audio"))
    check("sound 兼容字段", data.get("sound") is True, data.get("sound"))
    check("下发显示开关", data.get("show_clock") is False, data.get("show_clock"))
    check("下发预警状态", isinstance(data.get("state"), dict) and "overdue" in data["state"], type(data.get("state")))
    check("下发业务日期", bool(data.get("date")), data.get("date"))

    # 4) GET /api/boards
    st, boards = call("GET", "/api/boards")
    check("GET /api/boards 200", st == 200, st)
    scr = boards.get("screen") or {}
    check("看板总台返回 v2 配置", scr.get("version") == 2, scr.get("version"))
    check("看板总台返回 screen_catalog", len(boards.get("screen_catalog") or []) > 0, len(boards.get("screen_catalog") or []))
    check("看板总台配置顺序一致", [i.get("id") for i in (scr.get("items") or [])] == ["volume", "overview", "labor"], scr.get("items"))

    # 5) 大屏汇总周期上下文真的进到组件计算
    widget_spec = {"dataset": "labor_summary", "metrics": ["pick_group_rows"]}
    biz_date = str(data.get("date") or "")
    st_week, week_kpi = call(
        "POST", "/api/widget",
        {"widget_type": "kpi", "date": biz_date, "spec": widget_spec,
         "period": "week", "offset": 0},
    )
    st_month, month_kpi = call(
        "POST", "/api/widget",
        {"widget_type": "kpi", "date": biz_date, "spec": widget_spec,
         "period": "month", "offset": -1},
    )
    check("汇总 KPI 按周期请求成功", st_week == 200 and st_month == 200, (st_week, st_month))
    st_sum, summ = call(
        "GET", "/api/labor/summary?period=month&offset=-1&date=" + biz_date
    )
    month_rows = ((summ.get("groups") or {}).get("pick") or {}).get("rows")
    check("上一月汇总 KPI 与汇总接口一致",
          st_sum == 200 and month_kpi.get("value") == month_rows,
          (month_kpi.get("value"), month_rows))
    check("上期同期对比有值", "prev_value" in month_kpi or month_kpi.get("value") is None,
          month_kpi)

    # 6) 旧格式读时升级
    conn = sqlite3.connect(DB_COPY, timeout=20)
    conn.execute(
        "UPDATE meta SET value=? WHERE key='screen_config'",
        (json.dumps({"items": ["overview", "volume"], "interval": 12, "sound": True}),),
    )
    conn.commit()
    conn.close()
    st, body = call("GET", "/api/screen")
    cfg2 = body.get("config") or {}
    check("旧清单升级为对象", [i.get("id") for i in (cfg2.get("items") or [])] == ["overview", "volume"], cfg2.get("items"))
    check("旧 sound 升级为 beep", (cfg2.get("audio") or {}).get("mode") == "beep", cfg2.get("audio"))
    check("旧间隔保留", cfg2.get("interval") == 12, cfg2.get("interval"))

    print("")
    if failures:
        print("FAILURES: %d -> %s" % (len(failures), failures))
        return 1
    print("大屏配置接口测试全部通过（%d 项）" % checked)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        code = 1
    finally:
        cleanup()
    sys.stdout.flush()
    os._exit(code)
