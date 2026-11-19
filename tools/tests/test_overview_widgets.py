# -*- coding: utf-8 -*-
"""总览组件单元测试：库区进度数值标签 / 超期标红 / 动力电池组件列与金额单位。

覆盖点：
- 模板与组件库里的「库区作业进度」都开启了柱上数值；
- 存量布局迁移只把匹配的三序列柱图打开 show_values，其他组件不动、且幂等；
- 动力电池组件 14 列（无状态/经销商全称），金额列声明按元显示；
- 超期未复核明细逐行带 overdue 标记（前端据此标红），未复核数正确；
- 表格组件的 fields/hidden_columns 配置会真正裁剪下发的列。

用法：
    python tools/tests/test_overview_widgets.py
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api import startup  # noqa: E402
from backend.core import db  # noqa: E402
from backend.core import templates  # noqa: E402
from backend.domain import widgets  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _copy_db():
    src = os.path.join(BASE, "data", "dashboard.db")
    if not os.path.exists(src):
        return None
    tmp = tempfile.mkdtemp(prefix="overview_widgets_test_")
    dst = os.path.join(tmp, "dashboard.db")
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(src + suffix):
            shutil.copy2(src + suffix, dst + suffix)
    conn = sqlite3.connect(dst, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # 复制的是运行中的旧库：先补齐新表（全部 IF NOT EXISTS），再跑迁移，和启动流程一致。
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    return conn


def _widget(spec_list, key):
    for item in spec_list:
        if item.get("id") == key or item.get("key") == key:
            return item
    return None


def _layout(*widgets_):
    return {"widgets": list(widgets_)}


def main():
    conn = _copy_db()
    if conn is None:
        print("缺少 data/dashboard.db，跳过（首次启动服务后本测试才有意义）。")
        return 0
    today = db.today_str()
    now = db.now_str()
    try:
        # 1) 模板与组件库默认开启数值
        zone_widget = _widget(templates.PAGE_OVERVIEW, "pg-ov-zones")
        check("总览模板含库区作业进度柱图", zone_widget is not None)
        check("模板库区作业进度开启柱上数值",
              (zone_widget or {}).get("spec", {}).get("show_values") is True,
              str((zone_widget or {}).get("spec")))
        preset = _widget(widgets.PRESETS, "bar-zone-progress")
        check("组件库同名柱图开启柱上数值",
              (preset or {}).get("spec", {}).get("show_values") is True,
              str((preset or {}).get("spec")))

        # 2) 存量布局迁移
        zone_spec = {"dataset": "orders", "dimension": "zone",
                     "metrics": ["rows", "picked", "checked"], "show_values": False}
        other_bar = {"dataset": "orders", "dimension": "route", "metrics": ["rows", "picked"]}
        pie_spec = {"dataset": "lines", "dimension": "status", "metrics": ["rows"]}
        matched = {"id": "t-zone", "type": "bar", "title": "库区作业进度", "spec": zone_spec}
        kept = {"id": "t-route", "type": "bar", "title": "线路排行", "spec": other_bar}
        pie = {"id": "t-pie", "type": "pie", "title": "状态分布", "spec": pie_spec}
        conn.execute(
            "INSERT INTO dashboards(name, page_key, layout_json, version, updated_at) "
            "VALUES(?,?,?,?,?)",
            ("测试总览", "overview", json.dumps(_layout(matched, kept, pie), ensure_ascii=False), 7, now),
        )
        dash_id = conn.execute("SELECT id FROM dashboards WHERE name='测试总览'").fetchone()["id"]
        first = startup.ensure_zone_progress_values(conn)
        layout = json.loads(conn.execute(
            "SELECT layout_json, version FROM dashboards WHERE id=?", (dash_id,)).fetchone()["layout_json"])
        by_id = {item["id"]: item for item in layout["widgets"]}
        check("迁移执行后写回 meta", db.get_meta(conn, "zone_progress_values_v1") == "1")
        check("匹配的三序列柱图打开数值",
              by_id["t-zone"]["spec"].get("show_values") is True, str(by_id["t-zone"]["spec"]))
        check("不匹配的柱图保持原样",
              "show_values" not in by_id["t-route"]["spec"], str(by_id["t-route"]["spec"]))
        check("饼图未受影响", by_id["t-pie"]["spec"] == pie_spec, str(by_id["t-pie"]["spec"]))
        check("布局版本 +1",
              conn.execute("SELECT version FROM dashboards WHERE id=?", (dash_id,)).fetchone()["version"] == 8)
        second = startup.ensure_zone_progress_values(conn)
        check("迁移幂等（第二次不再更新）", second == 0, second)
        check("迁移首次确有更新", first >= 1, first)

        # 3) 动力电池组件列与金额单位
        conn.execute(
            "INSERT OR REPLACE INTO battery_parts(part_code, part_name, updated_at) VALUES(?,?,?)",
            ("BAT-TEST-1", "测试电池件", now),
        )
        conn.execute(
            "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
            "zone, doc_type, part_code, part_name, qty, amount, status, pick_time, check_time) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, "WAVE-BAT-OV", "WMS-BAT-1", "1", "BAT-GRP", "测试电池经销商",
             "C", "普通出库", "BAT-TEST-1", "测试电池件", 2, 12345.6, "已发运",
             today + " 09:00:00", today + " 10:00:00"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO battery_dealer_map(dealer_full, dealer_short, zone, doc_type, "
            "freight_free, region, carrier, dest_city, address, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("测试电池经销商", "电池经销商", "C", "普通出库", "否", "华东", "顺丰速运",
             "上海市", "上海市测试路 1 号", now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO battery_confirmations(order_date, reg_date, group_no, part_code, "
            "confirmed_by, confirmed_at) VALUES(?,?,?,?,?,?)",
            (today, today, "BAT-GRP", "BAT-TEST-1", 1, now),
        )
        payload = widgets._battery_payload(conn, today, True)
        keys = [column["key"] for column in payload["columns"]]
        check("电池组件 14 列", len(keys) == 14, keys)
        check("电池组件去掉状态与经销商全称",
              "confirmed" not in keys and "dealer_full" not in keys, keys)
        amount_col = [column for column in payload["columns"] if column["key"] == "amount"][0]
        check("电池金额列按元显示",
              amount_col.get("format") == "yuan" and amount_col.get("label") == "金额(元)", amount_col)
        row = [item for item in payload["rows"] if item.get("part_code") == "BAT-TEST-1"]
        check("电池组件能查到测试行", len(row) == 1, len(row))
        check("电池金额保持元（不再按万换算）",
              row and abs(float(row[0].get("amount") or 0) - 12345.6) < 0.01,
              row[0].get("amount") if row else None)
        check("电池组件地址来自映射",
              row and row[0].get("address") == "上海市测试路 1 号",
              row[0].get("address") if row else None)

        # 4) 超期未复核标红标记
        conn.execute(
            "INSERT OR REPLACE INTO dealer_map(full_name, short_name, region, route, updated_at) "
            "VALUES(?,?,?,?,?)",
            ("测试超期经销商", "超期经销商", "华东", "OVD线路", now),
        )
        db.refresh_dealer_lookup(conn)
        conn.execute(
            "INSERT OR REPLACE INTO route_settings(route, deadline, enabled, updated_at) VALUES(?,?,?,?)",
            ("OVD线路", "00:00", 1, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO wave_registry(biz_date, wave_no, created_by, created_at, "
            "updated_by, updated_at) VALUES(?,?,?,?,?,?)",
            (today, "WAVE-OVD", 1, now, 1, now),
        )
        for no, checked in ((1, True), (2, False)):
            conn.execute(
                "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
                "zone, doc_type, qty, amount, status, pick_time, check_time) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (today, "WAVE-OVD", "WMS-OVD-%s" % no, str(no), "GROUP-OVD", "测试超期经销商",
                 "C", "普通出库", 1, 100.0, "已发运", today + " 09:00:00",
                 today + " 10:00:00" if checked else None),
            )
        overdue = widgets._overdue_payload(conn, today, None, True)
        rows = [item for item in overdue["rows"] if item.get("group_no") == "GROUP-OVD"]
        check("超期组件能查到测试订单组", len(rows) == 1, [item.get("group_no") for item in overdue["rows"]])
        item = rows[0] if rows else {}
        check("超期行带 overdue 标记（前端据此标红）", item.get("overdue") is True, item)
        check("超期行未复核数正确", item.get("remaining") == 1, item.get("remaining"))
        check("超期组件所有行都标红", all(row.get("overdue") is True for row in overdue["rows"]),
              [row.get("overdue") for row in overdue["rows"]])

        # 表格显示字段（fields/column_order/hidden_columns）必须真的裁剪后端下发的列，
        # 否则「取消勾选运输单」只改了配置、页面照旧显示。
        fields = ["group_no", "dealer", "route", "zone", "lines", "checked",
                  "remaining", "amount", "deadline"]
        filtered = widgets.run(conn, today, None, {
            "dataset": "overdue",
            "fields": fields,
            "hidden_columns": ["wave_no", "tms_status"],
            "limit": 5,
        })
        keys = [col.get("key") for col in (filtered.get("columns") or [])]
        check("超期明细按 fields 裁剪并保留顺序", keys == fields, keys)
        check("超期明细不再下发未勾选的运输单列", "tms_status" not in keys, keys)
        check("超期明细行数据不受列裁剪影响",
              any(row.get("group_no") == "GROUP-OVD" for row in filtered.get("rows") or []),
              filtered.get("rows"))
    finally:
        conn.close()
    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
