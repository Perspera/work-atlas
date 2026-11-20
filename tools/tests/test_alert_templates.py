# -*- coding: utf-8 -*-
"""仓库下班时间 + 逐线路预警模板：解析、状态与通知去重。

预警时间口径：模板里配置的预警时间就是实际提醒时间（绝对时间），
不按仓库下班时间换算；下班时间只用于「超时」判定。

用法：
    python tools/tests/test_alert_templates.py
"""
import os
import sqlite3
import sys
import tempfile
import shutil
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import alerts  # noqa: E402

FAILS = []
BIZ = db.today_str()


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _conn(tmp):
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    return conn


def _wave(conn, wave, route, warehouse, rows, checked=0):
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, carrier_override) VALUES(?,?,?)",
        (BIZ, wave, route),
    )
    for i in range(rows):
        conn.execute(
            "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, warehouse, "
            "pick_time, check_time, amount) VALUES(?,?,?,?,?,?,?,?,?)",
            (BIZ, wave, wave + "-%d" % i, "1", wave + "G", warehouse,
             BIZ + " 08:00:00", (BIZ + " 09:00:00") if i < checked else "", 10),
        )


def _now(hhmm):
    return datetime.strptime(BIZ + " " + hhmm, "%Y-%m-%d %H:%M")


def main():
    tmp = tempfile.mkdtemp(prefix="alert_tpl_test_")
    try:
        conn = _conn(tmp)
        _wave(conn, "W1", "线路A", "WH1", 4, checked=1)
        _wave(conn, "W2", "线路B", "WH1", 2, checked=2)
        _wave(conn, "W3", "线路C", "WH2", 3, checked=0)

        tpl = alerts.templates(conn)
        check("迁移种出默认模板", len(tpl) == 1 and tpl[0]["is_default"], tpl)
        check("默认模板兜底行预警时间 17:00",
              any(l["route"] == "" and l["warn_time"] == "17:00" for l in tpl[0]["lines"]), tpl)
        check("模板行只返回预警时间", set(tpl[0]["lines"][0].keys()) == {"route", "warn_time"}, tpl)

        state = alerts.status_now(conn, BIZ, _now("17:10"))
        by_route = {i["route"]: i for i in state}
        check("线路取当日行数最多的仓库", by_route["线路A"]["warehouse"] == "WH1", by_route["线路A"])
        check("默认下班 17:30 / 预警 17:00",
              (by_route["线路A"]["off_time"], by_route["线路A"]["warn_at"]) == ("17:30", "17:00"),
              by_route["线路A"])
        check("17:10 到预警时间", by_route["线路A"]["state"] == "due_soon", by_route["线路A"]["state"])
        check("已完成线路优先显示 done", by_route["线路B"]["state"] == "done", by_route["线路B"]["state"])

        # 改晚下班时间不影响模板里的预警时间（不再换算）
        alerts.save_shift(conn, BIZ, "WH1", "18:30", None)
        later = {i["route"]: i for i in alerts.status_now(conn, BIZ, _now("17:10"))}
        check("改晚下班后 17:10 仍按模板 17:00 预警", later["线路A"]["state"] == "due_soon",
              later["线路A"])
        earlier = {i["route"]: i for i in alerts.status_now(conn, BIZ, _now("16:50"))}
        check("16:50 未到预警时间", earlier["线路A"]["state"] == "running", earlier["线路A"]["state"])
        check("预警时间取自模板而非下班时间", later["线路A"]["warn_at"] == "17:00",
              later["线路A"]["warn_at"])

        tid = alerts.save_template(conn, {
            "name": "加班模板",
            "is_default": False,
            "lines": [{"route": "线路A", "warn_time": "17:30"},
                      {"route": "", "warn_time": "17:10"}],
        })
        alerts.save_shift(conn, BIZ, "WH1", "18:30", tid)
        plan = {i["route"]: i for i in alerts.status_now(conn, BIZ, _now("17:20"))}
        check("线路A 配置 17:30：17:20 还未到点", plan["线路A"]["state"] == "running",
              plan["线路A"])
        check("兜底行 17:10 用于未配置线路", plan["线路C"]["state"] == "due_soon", plan["线路C"])
        check("线路A 预警时间 17:30", plan["线路A"]["warn_at"] == "17:30", plan["线路A"]["warn_at"])
        plan = {i["route"]: i for i in alerts.status_now(conn, BIZ, _now("17:35"))}
        check("17:35 线路A 到点预警", plan["线路A"]["state"] == "due_soon", plan["线路A"]["state"])

        # 当天没有作业数据时，列表仍应能显示模板里的预警时间（不依赖 status_now）
        empty_day = "2026-01-05"
        defaults = alerts.route_defaults(conn, empty_day)
        check("无作业数据仍返回模板预警时间",
              defaults.get("线路A", {}).get("warn_at") == "17:00"
              and defaults.get("线路A", {}).get("off_time") == "17:30"
              and defaults.get("线路A", {}).get("template_name") == "标准模板",
              defaults.get("线路A"))
        defaults_biz = alerts.route_defaults(conn, BIZ)
        check("有作业数据时取仓库下班时间与所选模板",
              defaults_biz.get("线路A", {}).get("off_time") == "18:30"
              and defaults_biz.get("线路A", {}).get("warn_at") == "17:30"
              and defaults_biz.get("线路A", {}).get("template_name") == "加班模板",
              defaults_biz.get("线路A"))

        # 通知去重：同一预警时间只发一次；模板改点后允许再发一次
        alerts.save_shift(conn, BIZ, "WH1", "17:30", None)
        alerts.save_shift(conn, BIZ, "WH2", "17:30", None)
        conn.execute("INSERT INTO route_owners(route, user_id) VALUES('线路A', 7)")
        first = alerts.generate(conn, BIZ, _now("17:10"))
        second = alerts.generate(conn, BIZ, _now("17:10"))
        check("到点通知只发一次", first == 1 and second == 0, (first, second))
        row = conn.execute(
            "SELECT title, body, dedupe_key FROM notifications WHERE route='线路A'"
        ).fetchone()
        check("预警文案含模板预警时间",
              "线路预警" in row["title"] and "预警时间 17:00" in row["body"], dict(row))

        default_id = alerts.default_template_id(conn)
        alerts.save_template(conn, {
            "id": default_id,
            "name": "标准模板",
            "is_default": True,
            "lines": [{"route": "", "warn_time": "17:05"}],
        })
        third = alerts.generate(conn, BIZ, _now("17:10"))
        check("模板改点后可再提醒一次", third == 1, third)

        ok, _ = alerts.delete_template(conn, default_id)
        check("默认模板不能删除", not ok)
        alerts.save_shift(conn, BIZ, "WH1", "17:30", tid)
        ok, _ = alerts.delete_template(conn, tid)
        check("被仓库引用的模板不能删除", not ok)
        alerts.save_shift(conn, BIZ, "WH1", "17:30", None)
        ok, _ = alerts.delete_template(conn, tid)
        check("未被引用的模板可删除", ok)

        if FAILS:
            print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
            return 1
        print("\n全部通过。")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
