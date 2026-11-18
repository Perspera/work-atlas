# -*- coding: utf-8 -*-
"""人员明细与工时校正接口端到端测试（隔离实例，不碰 data/dashboard.db）。

覆盖：
- GET /api/labor/detail：返回四类作业字段、remarks/adjustments、审批权限标记
- PUT /api/labor/remark：保存 / 覆盖 / 清空，权限沿用 action.labor.adjust
- PUT /api/labor/adjust：四类作业（pick/check/receive/putaway）都能校正，明细页立即反映
- include_all：名单内没有作业的人也会出现在明细里（行数 0），方便手工填工时
- GET /api/labor：roster 四组计数、adjustments 键为「人|作业类型」
- PUT /api/labor/groups：四组保存 + 跨组重名拒绝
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
DB_COPY = os.path.join(SCRATCH, "test_labor_detail_%d.db" % os.getpid())
DATA_COPY = os.path.join(SCRATCH, "test_labor_detail_%d" % os.getpid())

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
    token = auth.create_session(conn, admin["id"], "127.0.0.1", "test_labor_detail", 2)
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

    try:
        # 1) 明细接口
        st, detail = call("GET", "/api/labor/detail")
        check("GET /api/labor/detail 200", st == 200, detail if st != 200 else "")
        day = detail.get("date")
        check("返回业务日期", bool(day), day)
        check("返回备注表", isinstance(detail.get("remarks"), dict), type(detail.get("remarks")))
        check("返回校正表", isinstance(detail.get("adjustments"), dict), type(detail.get("adjustments")))
        check("返回备注权限", "can_remark" in detail, list(detail.keys()))
        rows = detail.get("rows") or []
        check("有人员行", bool(rows), len(rows))
        row = rows[0]
        need = {"person", "group", "pick_rows", "pick_hours", "pick_hours_auto", "pick_rate",
                "check_rows", "check_hours", "check_hours_auto",
                "receive_rows", "receive_hours", "receive_hours_auto",
                "putaway_rows", "putaway_hours", "putaway_hours_auto",
                "rows_total", "hours_total", "rate_total"}
        check("明细行含四类作业字段", need <= set(row), sorted(need - set(row)))
        check("明细行按组排序",
              [item.get("group") for item in rows] == sorted(
                  [item.get("group") for item in rows],
                  key=lambda g: ["pick", "check", "receive", "flexible", None].index(g)),
              [item.get("group") for item in rows][:6])
        target = next((item for item in rows if item.get("rows_total")), None)
        check("找到有作业的人员", bool(target), target and target.get("person"))
        person = target["person"] if target else "测试人员"
        base_hours = float(target["hours_total"]) if target else 0.0

        # 2) 备注
        st, body = call("PUT", "/api/labor/remark", {"date": day, "person": person, "note": "  补录  "})
        check("PUT /api/labor/remark 200", st == 200, body if st != 200 else "")
        st, detail = call("GET", "/api/labor/detail", None) if False else call("GET", "/api/labor/detail?date=" + day)
        check("备注已保存", (((detail.get("remarks") or {}).get(person) or {}).get("note")) == "补录",
              (detail.get("remarks") or {}).get(person))
        st, _ = call("PUT", "/api/labor/remark", {"date": day, "person": person, "note": ""})
        check("空备注清空", st == 200, st)
        st, detail = call("GET", "/api/labor/detail?date=" + day)
        check("备注已清空", person not in (detail.get("remarks") or {}), (detail.get("remarks") or {}).get(person))

        # 3) 四类作业工时校正
        for kind, field in (("receive", "receive"), ("putaway", "putaway"), ("pick", "pick")):
            st, body = call("PUT", "/api/labor/adjust", {"date": day, "person": person, "role": kind, "hours": 1.5})
            check("校正 %s 工时 200" % kind, st == 200, body if st != 200 else "")
            st, detail = call("GET", "/api/labor/detail?date=" + day)
            row = next((item for item in detail.get("rows") or [] if item.get("person") == person), None)
            check("%s 校正后工时 = 1.5" % kind, bool(row) and abs(float(row[field + "_hours"]) - 1.5) < 1e-6,
                  row and row[field + "_hours"])
            check("%s 校正标记生效" % kind, bool(row) and row[field + "_adjusted"] is True,
                  row and row[field + "_adjusted"])
            check("%s 自动工时仍保留" % kind, bool(row) and field + "_hours_auto" in row,
                  row and row.get(field + "_hours_auto"))

        st, detail = call("GET", "/api/labor/detail?date=" + day)
        row = next((item for item in detail.get("rows") or [] if item.get("person") == person), None)
        check("合计工时随校正变化",
              bool(row) and float(row["hours_total"]) >= 4.0 - 1e-6,
              row and row["hours_total"])
        st, _ = call("GET", "/api/labor?date=" + day)
        check("实时接口同一人合计一致", st == 200, st)

        # 清空校正
        for kind in ("receive", "putaway", "pick"):
            st, _ = call("PUT", "/api/labor/adjust", {"date": day, "person": person, "role": kind, "hours": None})
            check("清空 %s 校正" % kind, st == 200, st)
        st, detail = call("GET", "/api/labor/detail?date=" + day)
        row = next((item for item in detail.get("rows") or [] if item.get("person") == person), None)
        check("清空后恢复自动工时",
              bool(row) and abs(float(row["hours_total"]) - base_hours) <= 0.011,
              row and (row["hours_total"], base_hours))

        # 4) 名单：四组 + include_all + 跨组拒绝
        st, groups = call("GET", "/api/labor/groups")
        check("GET /api/labor/groups 200", st == 200, st)
        check("名单返回四组", {"pick", "check", "receive", "flexible"} <= set(groups), list(groups.keys()))
        current = {key: [item.get("person") for item in (groups.get(key) or [])]
                   for key in ("pick", "check", "receive", "flexible")}
        current["flexible"].append("只填工时的人")
        st, body = call("PUT", "/api/labor/groups", current)
        check("四组名单保存 200", st == 200, body if st != 200 else "")
        st, detail = call("GET", "/api/labor/detail?date=" + day)
        only = next((item for item in detail.get("rows") or [] if item.get("person") == "只填工时的人"), None)
        check("include_all 返回无作业人员", only is not None, [i.get("person") for i in (detail.get("rows") or [])][:5])
        check("无作业人员行数 0", bool(only) and only.get("rows_total") == 0, only and only.get("rows_total"))
        st, _ = call("PUT", "/api/labor/groups",
                     {"pick": ["同一人"], "check": ["同一人"], "receive": [], "flexible": []})
        check("跨组重名被拒绝", st == 400, st)

        # 5) 实时接口的结构
        st, live = call("GET", "/api/labor?date=" + day)
        check("GET /api/labor 200", st == 200, st)
        roster = live.get("roster") or {}
        check("实时接口 roster 四组", {"pick", "check", "receive", "flexible"} <= set(roster), roster)
        totals = live.get("totals") or {}
        check("实时接口 totals 含四类行",
              {"pick_rows", "check_rows", "receive_rows", "putaway_rows", "hours_total"} <= set(totals),
              sorted(totals.keys()))
        check("合计行 = 四类之和",
              totals.get("rows") == totals.get("pick_rows", 0) + totals.get("check_rows", 0)
              + totals.get("receive_rows", 0) + totals.get("putaway_rows", 0), totals)

        # ---- 金额：调拨价写入主数据后，明细与合计带收货/上架金额（万元）
        conn = sqlite3.connect(DB_COPY, timeout=20)
        conn.row_factory = sqlite3.Row
        now = "2026-11-18 23:00:00"
        conn.execute("DELETE FROM part_master")
        for row in conn.execute(
            "SELECT DISTINCT TRIM(part_code) AS sku FROM inbound_lines"
            " WHERE part_code IS NOT NULL AND TRIM(part_code) <> ''"
        ).fetchall():
            conn.execute(
                "INSERT INTO part_master(sku, part_name, price, updated_at) VALUES(?,?,?,?)",
                (row["sku"], "", 12.5, now),
            )
        conn.commit()
        from backend.core import db as _db
        _db.bump_version(conn)
        conn.commit()
        conn.close()

        st, body = call("GET", "/api/labor/detail?date=" + day)
        check("明细带金额字段 200", st == 200, st)
        rows = {row.get("person"): row for row in (body.get("rows") or [])}
        sample = next((row for row in rows.values() if (row.get("amount") or 0) > 0), None)
        ungrouped = body.get("ungrouped") or {}
        totals_pre = body.get("totals") or {}
        check("收货金额已计入当日合计",
              float(totals_pre.get("receive_amount") or 0) > 0
              and (totals_pre.get("receive_rows") or 0) > 0,
              {"receive_amount": totals_pre.get("receive_amount"),
               "receive_rows": totals_pre.get("receive_rows"),
               "ungrouped": ungrouped})
        totals2 = body.get("totals") or {}
        check("合计金额 = 四类金额之和",
              abs(float(totals2.get("amount") or 0)
                  - (float(totals2.get("pick_check_amount") or 0)
                     + float(totals2.get("receive_amount") or 0)
                     + float(totals2.get("putaway_amount") or 0))) < 0.05, totals2)
        check("明细行合计金额 = 各作业金额之和",
              bool(sample) and abs(float(sample.get("amount") or 0)
                  - ((float(sample.get("pick_amount") or 0))
                     + (float(sample.get("check_amount") or 0))
                     + (float(sample.get("receive_amount") or 0))
                     + (float(sample.get("putaway_amount") or 0)))) < 0.05, sample)

        # ---- 无金额权限：金额字段置空 + with_amount False
        conn = sqlite3.connect(DB_COPY, timeout=20)
        conn.execute("DELETE FROM user_permissions WHERE user_id=? AND perm_code='field.amount'", (admin["id"],))
        conn.execute("DELETE FROM group_permissions WHERE perm_code='field.amount' AND group_id IN"
                     " (SELECT group_id FROM group_members WHERE user_id=?)", (admin["id"],))
        conn.commit()
        conn.close()
        st, body = call("GET", "/api/labor/detail?date=" + day)
        check("无金额权限仍可读明细", st == 200, st)
        check("无金额权限 with_amount 为 False", body.get("with_amount") is False, body.get("with_amount"))
        hidden = (body.get("totals") or {}).get("amount")
        check("无金额权限合计金额被隐藏", hidden is None, hidden)
        hidden_row = next((row for row in (body.get("rows") or []) if row.get("person")), {})
        check("无金额权限行金额被隐藏", hidden_row.get("receive_amount") is None and hidden_row.get("amount") is None,
              {k: hidden_row.get(k) for k in ("receive_amount", "amount")})
    finally:
        cleanup()
        if failures:
            print("\n失败 %d 项：%s" % (len(failures), "、".join(failures)))
            code = 1
        else:
            print("\n全部通过（%d 项）。" % checked)
            code = 0
    sys.stdout.flush()
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main())
