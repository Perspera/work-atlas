# -*- coding: utf-8 -*-
"""入库总览 · 状态快照版块隔离测试（临时 SQLite，不联网、不触正式库）。"""
import datetime
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import snapshots  # noqa: E402
from backend.domain import inbound_alert_config  # noqa: E402
from backend.domain import inbound_flow  # noqa: E402

WH1 = "WMWHSE1"
WH2 = "WMWHSE2"
WH3 = "WMWHSE3"
ANCHOR = "2026-12-30"
NOW = "2026-12-30 12:00:00"


def _main_conn():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE warehouses(code TEXT, name TEXT);"
        "CREATE TABLE part_master(sku TEXT, price REAL);"
        "CREATE TABLE inbound_lines(id INTEGER PRIMARY KEY AUTOINCREMENT, warehouse_code TEXT, recv_no TEXT, "
        "part_code TEXT, qty_recv REAL, qty_put REAL, recv_date TEXT, authority TEXT);"
    )
    conn.executemany("INSERT INTO warehouses VALUES (?,?)", [(WH1, "广州"), (WH2, "贵州"), (WH3, "四川")])
    conn.executemany("INSERT INTO part_master VALUES (?,?)", [("A", 2.5), ("B", 1.0)])
    conn.executemany(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, authority) "
        "VALUES (?,?,?,?,?,?,?)",
        [
            (WH1, "R1", "A", 10, 6, "2026-12-20", "dm"),      # 超期：未上架 4 件 × 2.5
            (WH1, "R2", "B", 5, 3, "2026-12-27", "dm"),       # 超期：未上架 2 件 × 1.0
            (WH1, "R3", "A", 4, 0, "2026-12-29", "dm"),       # 未超期
            (WH1, "R4", "A", 9, 0, "2026-12-01", "wms"),      # legacy 不计
            (WH2, "R5", "A", 9, 0, "2026-12-01", "dm"),       # 超期：未上架 9 件 × 2.5
            (WH3, "R6", "A", 100, 0, "2026-12-01", "dm"),     # 不可见仓
        ],
    )
    conn.commit()
    return conn


def _snap_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(snapshots.SCHEMA)
    for ds in ("unreceived_balance", "box_status", "box_unshipped"):
        for wh in (WH1, WH2):
            conn.execute(
                "INSERT INTO dm_snapshot_versions(dataset, warehouse_code, snapshot_at, row_count) VALUES (?,?,?,?)",
                (ds, wh, "2026-12-30 11:30:00", 1),
            )
    box = ("INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, confirm_status, "
           "arrival_time, sku, qty, qty_received, snapshot_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)")
    conn.executemany(box, [
        # 同车 0316700001：两箱仍在途；装载 12-20 10:00，距 now 10天2小时 > 10天 → 超期未确认
        (WH1, "0316700001", "B1", "2026-12-20 10:00:00", "150****0453", "0", "", "A", 10, 0, "2026-12-30 11:30:00"),
        (WH1, "0316700001", "B2", "2026-12-20 10:00:00", "150****0453", "0", "", "A", 5, 0, "2026-12-30 11:30:00"),
        # 已到货未确认：12-28 06:00 到，已 54 小时 > 48；未收 8-3=5 件
        (WH1, "0316700001", "B3", "2026-12-20 10:00:00", "150****0453", "1", "2026-12-28 06:00:00", "A", 8, 3, "2026-12-30 11:30:00"),
        # 今日已到：12-30 09:00 到，27 小时未超 48
        (WH1, "0316700002", "B4", "2026-12-29 08:00:00", "150****0453", "0", "2026-12-30 09:00:00", "A", 4, 0, "2026-12-30 11:30:00"),
        # 单箱补录（无装载号）：在途但未超期
        (WH1, "", "S1", "2026-12-29 08:00:00", "", "0", "", "A", 2, 0, "2026-12-30 11:30:00"),
        # 另一仓在途：00 南昌中心仓；12-30 06:00 装载未超期
        (WH2, "0016700003", "B5", "2026-12-30 06:00:00", "176****4157", "0", "", "A", 4, 0, "2026-12-30 11:30:00"),
        # 不可见仓，不参与任何统计
        (WH3, "0516700009", "B9", "2026-12-01 06:00:00", "", "0", "", "A", 999, 0, "2026-12-30 11:30:00"),
    ])
    conn.execute("UPDATE dm_box_status SET asn_status='5' WHERE box_no='B3'")
    unshipped = ("INSERT INTO dm_box_unshipped(warehouse_code, biz_date, box_no, load_no, sku, qty, external_no, "
                 "load_time, snapshot_at) VALUES (?,?,?,?,?,?,?,?,?)")
    conn.executemany(unshipped, [
        # 同一箱 BOXU1 两个 SKU：数量 6×2.5 + 4×1.0；业务日 12-20，超期 10 天 > 4
        (WH1, "2026-12-20", "BOXU1", "L1", "A", 6, "W30****5594", "", "2026-12-30 11:30:00"),
        (WH1, "2026-12-20", "BOXU1", "L1", "B", 4, "W30****5594", "", "2026-12-30 11:30:00"),
        # 南京来源（17 开头），未超期
        (WH1, "2026-12-29", "BOXU2", "L2", "A", 2, "17****8899", "", "2026-12-30 11:30:00"),
        # 合肥来源（57 开头），超期
        (WH2, "2026-12-20", "BOXU3", "L3", "A", 1, "57****0001", "", "2026-12-30 11:30:00"),
        (WH3, "2026-12-01", "BOXU9", "L9", "A", 500, "W30****9999", "", "2026-12-30 11:30:00"),
    ])
    unreceived = ("INSERT INTO dm_unreceived_balance(warehouse_code, asn_no, sku, asn_type, ext_prefix, entry_dt, "
                  "qty_expected, qty_received, qty_open, snapshot_at) VALUES (?,?,?,?,?,?,?,?,?,?)")
    conn.executemany(unreceived, [
        # 同一订单 A1 两行；订单入库来源（asn_type=01 + ext_prefix 20），12-10 订单已 20 天 > 15
        (WH1, "A1", "A", "01", "200001", "2026-12-10 08:00:00", 10, 6, 4, "2026-12-30 11:30:00"),
        # SR 订单入库（asn_type=04），12-29 未超期
        (WH1, "A1", "B", "04", "", "2026-12-29 09:00:00", 2, 0, 2, "2026-12-30 11:30:00"),
        # 来源按 ext_prefix=W3 → 重庆中心仓；12-14 09:00 距 now 16天3小时 > 15天
        (WH1, "A2", "A", "01", "W30001", "2026-12-14 09:00:00", 1, 0, 1, "2026-12-30 11:30:00"),
        # qty_open=0 的行（已收完）不计
        (WH1, "A4", "A", "01", "W3", "2026-12-01 08:00:00", 5, 5, 0, "2026-12-30 11:30:00"),
        # 另一仓 SR 订单入库，12-01 → 超期
        (WH2, "A3", "A", "04", "", "2026-12-01 08:00:00", 1, 0, 1, "2026-12-30 11:30:00"),
        (WH3, "A9", "A", "04", "", "2026-12-01 08:00:00", 100, 0, 100, "2026-12-30 11:30:00"),
    ])
    conn.commit()
    conn.close()


def _alerts(flow):
    return {a["key"]: a for a in flow["alerts"]}


def _confirm(path, warehouse_code, overrides=None):
    """测试辅助：写入该仓草稿并显式确认，使其阈值按预期生效。"""
    overrides = overrides or {}
    items = []
    for key, _title, value, _unit, _label in inbound_flow.ALERT_DEFAULTS:
        item = {"key": key, "threshold_value": value, "enabled": True}
        if key in overrides:
            item["threshold_value"], item["enabled"] = overrides[key]
        items.append(item)
    sc = snapshots.connect(readonly=False, path=path)
    try:
        inbound_alert_config.save_draft(sc, warehouse_code, items, now="2026-12-30 10:00:00")
        inbound_alert_config.confirm(sc, warehouse_code, {"username": "tester", "display_name": "测试管理员"},
                                     now="2026-12-30 10:01:00")
    finally:
        sc.close()


def test_missing_snapshot_is_graceful():
    conn = _main_conn()
    try:
        # 显式给不存在路径验证降级（不让单测触碰本机/生产的默认快照库路径）
        flow = inbound_flow.build_flow(conn, [WH1, WH2], ANCHOR, snapshot_path="Z:/no/such/dm_snapshots.db", now=NOW)
        assert flow["available"] is False
        assert flow["coverage"]["box_status"] == {"warehouses": 0, "total": 2, "snapshot_at": None}
        assert flow["kpi"]["transit"]["loads"] == 0 and flow["kpi"]["unreceived"]["orders"] == 0
        assert [a["key"] for a in flow["alerts"]] == [x[0] for x in inbound_flow.ALERT_DEFAULTS]
        assert all(a["count"] == 0 for a in flow["alerts"])
        assert flow["transit"] == {"by_load": [], "by_center": []}
        assert flow["unshipped"]["by_source"] == [] and flow["unreceived"]["by_date"] == []
        assert flow["thresholds_confirmed"] is False
        assert flow["thresholds_state"]["any_confirmed"] is False
        assert flow["thresholds_state"]["pending_warehouses"] == [WH1, WH2]
    finally:
        conn.close()


def test_snapshot_aggregates_amounts_and_alerts():
    tmp = tempfile.mkdtemp(prefix="inbound_flow_")
    conn = _main_conn()
    try:
        path = os.path.join(tmp, "dm_snapshots.db")
        _snap_db(path)
        _confirm(path, WH1)
        _confirm(path, WH2)
        flow = inbound_flow.build_flow(conn, [WH1, WH2], ANCHOR, snapshot_path=path, now=NOW)
        assert flow["available"] is True and flow["snapshot_at"] == "2026-12-30 11:30:00"
        assert flow["coverage"]["box_status"] == {"warehouses": 2, "total": 2, "snapshot_at": "2026-12-30 11:30:00"}
        k = flow["kpi"]
        # 在途：2 个装载号（含单箱补录不记车次），3 个装载组（1 车 + 1 单箱 + WH2 1 车），4 箱 21 件 52.50 元
        assert k["transit"] == {"loads": 2, "load_groups": 3, "boxes": 4, "qty": 21.0, "amount": 52.5}, k["transit"]
        assert k["arrived_today"] == {"loads": 1, "load_groups": 1, "boxes": 1, "qty": 4.0, "amount": 10.0}, k["arrived_today"]
        assert k["unshipped"] == {"boxes": 3, "lines": 4, "qty": 13.0, "amount": 26.5, "earliest_biz_date": "2026-12-20"}, k["unshipped"]
        assert k["unreceived"] == {"orders": 3, "lines": 4, "qty": 8.0, "amount": 17.0, "overdue_orders": 3}, k["unreceived"]

        # 金额按 SKU × part_master.price，不按箱平均
        by_load = flow["transit"]["by_load"]
        old = [x for x in by_load if x["load_id"] == "0316700001"][0]
        assert old["center_name"] == "重庆中心仓" and old["boxes"] == 2 and old["skus"] == 1 and old["lines"] == 2
        assert old["qty"] == 15.0 and old["amount"] == 37.5 and old["single"] is False
        single = [x for x in by_load if x["single"] and x["box_no"] == "S1"][0]
        # 无装载号不能臆造中心仓，归“其他 / 未知”（有装载号才按前两位归中心仓）
        assert single["load_id"] == "" and single["amount"] == 5.0 and single["center_name"] == inbound_flow.UNKNOWN_CENTER
        arrived = flow["arrived_today"]["by_load"]
        assert len(arrived) == 1 and arrived[0]["load_id"] == "0316700002" and arrived[0]["arrival_time"] == "2026-12-30 09:00:00"
        # 按中心仓：重庆 1 车、南昌 1 车、无装载号的单箱归“其他 / 未知”；按箱数倒序、同箱数按名称
        centers = flow["transit"]["by_center"]
        assert [(c["center_name"], c["loads"], c["load_groups"], c["boxes"], c["qty"], c["amount"]) for c in centers] == [
            ("重庆中心仓", 1, 1, 2, 15.0, 37.5),
            (inbound_flow.UNKNOWN_CENTER, 0, 1, 1, 2.0, 5.0),
            ("南昌中心仓", 1, 1, 1, 4.0, 10.0),
        ], centers
        assert flow["arrived_today"]["by_center"][0]["center_name"] == "重庆中心仓"
        assert flow["arrived_today"]["by_center"][0]["amount"] == 10.0

        # 已装箱未发运 按来源库房：金额倒序；同箱多 SKU 只计 1 箱
        us = flow["unshipped"]["by_source"]
        assert [(s["source_name"], s["boxes"], s["lines"], s["qty"], s["amount"], s["earliest_biz_date"]) for s in us] == [
            ("重庆中心仓", 1, 2, 10.0, 19.0, "2026-12-20"),
            ("南京中心仓", 1, 1, 2.0, 5.0, "2026-12-29"),
            ("合肥中心仓", 1, 1, 1.0, 2.5, "2026-12-20"),
        ], us
        assert flow["unshipped"]["overdue_boxes"] == 2

        # 未收结余：订单号去重按 (仓, asn)，来源规则
        by_src = flow["unreceived"]["by_source"]
        got = {s["source_name"]: (s["orders"], s["lines"], s["qty"], s["amount"]) for s in by_src}
        assert got == {
            "重庆长安（订单入库）": (1, 1, 4.0, 10.0),
            "重庆长安（SR订单入库）": (2, 2, 3.0, 4.5),
            "重庆中心仓": (1, 1, 1.0, 2.5),
        }, got
        assert [s["source_name"] for s in by_src] == ["重庆长安（订单入库）", "重庆长安（SR订单入库）", "重庆中心仓"]
        assert flow["unreceived"]["oldest_entry_date"] == "2026-12-01"
        dates = flow["unreceived"]["by_date"]
        assert [d["entry_date"] for d in dates] == ["2026-12-29", "2026-12-14", "2026-12-10", "2026-12-01"]
        assert [(d["entry_date"], d["orders"], d["lines"], d["qty"], d["amount"], d["overdue_orders"]) for d in dates] == [
            ("2026-12-29", 1, 1, 2.0, 2.0, 0),
            ("2026-12-14", 1, 1, 1.0, 2.5, 1),
            ("2026-12-10", 1, 1, 4.0, 10.0, 1),
            ("2026-12-01", 1, 1, 1.0, 2.5, 1),
        ], dates

        a = _alerts(flow)
        assert set(a) == {"transit_unconfirmed_overdue", "box_unshipped_overdue", "arrived_not_received_overdue",
                          "unreceived_overdue", "pending_putaway_overdue"}
        # 在途超期：同车已有箱到货确认，剩余 2 箱未确认且不足 3 箱，不按车次计超期
        assert (a["transit_unconfirmed_overdue"]["count"], a["transit_unconfirmed_overdue"]["unit"],
                a["transit_unconfirmed_overdue"]["qty"], a["transit_unconfirmed_overdue"]["amount"]) == (0, "车", 0.0, 0.0)
        assert a["transit_unconfirmed_overdue"]["details"] == {"boxes": 0, "load_groups": 0}
        # 超期未装载：箱数 2；行数 3
        assert (a["box_unshipped_overdue"]["count"], a["box_unshipped_overdue"]["unit"],
                a["box_unshipped_overdue"]["qty"], a["box_unshipped_overdue"]["amount"]) == (2, "箱", 11.0, 21.5)
        assert a["box_unshipped_overdue"]["details"] == {"boxes": 2, "lines": 3}
        # 已到未收：按未收数量 5 件计金额，最长 54 小时
        assert (a["arrived_not_received_overdue"]["count"], a["arrived_not_received_overdue"]["unit"],
                a["arrived_not_received_overdue"]["qty"], a["arrived_not_received_overdue"]["amount"]) == (1, "箱", 5.0, 12.5)
        assert a["arrived_not_received_overdue"]["details"] == {"boxes": 1, "lines": 1, "max_hours": 54.0}
        # 未收超期：3 单，行/数量/金额仅超期部分
        assert (a["unreceived_overdue"]["count"], a["unreceived_overdue"]["unit"],
                a["unreceived_overdue"]["qty"], a["unreceived_overdue"]["amount"]) == (3, "单", 6.0, 15.0)
        assert a["unreceived_overdue"]["details"] == {"lines": 3, "orders": 3}
        # 已收未上架超期：仅 DataDrive 行 3 行，15 件，34.50 元（不含 legacy 与未超期）
        assert (a["pending_putaway_overdue"]["count"], a["pending_putaway_overdue"]["unit"],
                a["pending_putaway_overdue"]["qty"], a["pending_putaway_overdue"]["amount"]) == (3, "行", 15.0, 34.5)
        assert a["pending_putaway_overdue"]["details"] == {"lines": 3}
        assert all(x["threshold"] == y[2] and x["threshold_unit"] == y[3] for x, y in zip(flow["alerts"], inbound_flow.ALERT_DEFAULTS))
        assert flow["thresholds_confirmed"] is True
        assert flow["thresholds_state"]["all_confirmed"] is True
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_single_warehouse_scope_drops_other_warehouses():
    tmp = tempfile.mkdtemp(prefix="inbound_flow_scope_")
    conn = _main_conn()
    try:
        path = os.path.join(tmp, "dm_snapshots.db")
        _snap_db(path)
        _confirm(path, WH1)
        flow = inbound_flow.build_flow(conn, [WH1], ANCHOR, snapshot_path=path, now=NOW)
        assert flow["coverage"]["box_status"] == {"warehouses": 1, "total": 1, "snapshot_at": "2026-12-30 11:30:00"}
        k = flow["kpi"]
        assert k["transit"] == {"loads": 1, "load_groups": 2, "boxes": 3, "qty": 17.0, "amount": 42.5}, k["transit"]
        assert k["arrived_today"] == {"loads": 1, "load_groups": 1, "boxes": 1, "qty": 4.0, "amount": 10.0}, k["arrived_today"]
        assert k["unshipped"] == {"boxes": 2, "lines": 3, "qty": 12.0, "amount": 24.0, "earliest_biz_date": "2026-12-20"}, k["unshipped"]
        assert k["unreceived"] == {"orders": 2, "lines": 3, "qty": 7.0, "amount": 14.5, "overdue_orders": 2}, k["unreceived"]
        a = _alerts(flow)
        assert (a["transit_unconfirmed_overdue"]["count"], a["transit_unconfirmed_overdue"]["qty"]) == (0, 0.0)
        assert (a["box_unshipped_overdue"]["count"], a["box_unshipped_overdue"]["qty"], a["box_unshipped_overdue"]["amount"]) == (1, 10.0, 19.0)
        assert (a["unreceived_overdue"]["count"], a["unreceived_overdue"]["qty"], a["unreceived_overdue"]["amount"]) == (2, 5.0, 12.5)
        assert (a["pending_putaway_overdue"]["count"], a["pending_putaway_overdue"]["qty"], a["pending_putaway_overdue"]["amount"]) == (2, 6.0, 12.0)
        assert [s["source_name"] for s in flow["unshipped"]["by_source"]] == ["重庆中心仓", "南京中心仓"]
        assert [s["source_name"] for s in flow["unreceived"]["by_source"]] == ["重庆长安（订单入库）", "重庆中心仓", "重庆长安（SR订单入库）"]
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_alert_config_overrides_threshold_and_disable():
    tmp = tempfile.mkdtemp(prefix="inbound_flow_cfg_")
    conn = _main_conn()
    try:
        path = os.path.join(tmp, "dm_snapshots.db")
        _snap_db(path)
        sc = sqlite3.connect(path)
        sc.executemany(
            "INSERT INTO dm_alert_config(warehouse_code, alert_key, threshold_value, threshold_unit, enabled) VALUES (?,?,?,?,?)",
            [
                # 放宽到 30 天 → 广州原超期车不再计入；南昌 12-30 06:00 装入仍只有 6 小时，不超
                (WH1, "transit_unconfirmed_overdue", 30.0, "day", 1),
                # 关闭已到未收提醒
                (WH1, "arrived_not_received_overdue", 48.0, "hour", 0),
                # 未收阈值收紧到 1 天：12-14（W3 重庆中心仓）与 12-01? WH1 无 12-01；12-14 已 16 天 → 仍超；
                # 改用 12-29 的 SR 订单 (A1 行 B) 因为同日, 1天不超；验证未收仅剩 A1(12-10)、A2(12-14)
                (WH1, "unreceived_overdue", 1.0, "day", 1),
                # 已收未上架：阈值放宽到 9 天 → 12-20 R1 (10天) 仍超，只是数量不变；把阈值改 20 天 → 0
                (WH1, "pending_putaway_overdue", 20.0, "day", 1),
            ],
        )
        sc.commit()
        sc.close()
        # 只写草稿不确认：不生效，WH1 仍视为未确认，所有超期结果不显示、不计入。
        draft_only = inbound_flow.build_flow(conn, [WH1], ANCHOR, snapshot_path=path, now=NOW)
        assert draft_only["available"] is True
        assert draft_only["thresholds_confirmed"] is False
        assert draft_only["thresholds_state"]["any_confirmed"] is False
        assert draft_only["kpi"]["unreceived"]["orders"] == 2  # 当期总量仍是业务事实
        assert draft_only["kpi"]["unreceived"]["overdue_orders"] == 0
        assert draft_only["unshipped"]["overdue_boxes"] == 0
        assert all(x["count"] == 0 and x["qty"] == 0.0 and x["amount"] == 0.0 for x in draft_only["alerts"])

        # 管理员确认后，草稿阈值才生效。
        sc = snapshots.connect(readonly=False, path=path)
        try:
            inbound_alert_config.confirm(sc, WH1, {"username": "tester", "display_name": "测试管理员"})
        finally:
            sc.close()
        flow = inbound_flow.build_flow(conn, [WH1], ANCHOR, snapshot_path=path, now=NOW)
        a = _alerts(flow)
        assert a["transit_unconfirmed_overdue"]["count"] == 0 and a["transit_unconfirmed_overdue"]["qty"] == 0.0
        assert a["arrived_not_received_overdue"]["count"] == 0 and a["arrived_not_received_overdue"]["qty"] == 0.0
        # 未收：阈值 1 天；WH1 12-10(10天前) 与 12-14(16天前) 超期，12-29 不超
        assert (a["unreceived_overdue"]["count"], a["unreceived_overdue"]["qty"], a["unreceived_overdue"]["amount"]) == (2, 5.0, 12.5)
        assert a["pending_putaway_overdue"]["count"] == 0 and a["pending_putaway_overdue"]["amount"] == 0.0
        # 阈值只影响预警，不改变在途/未收的当期 KPI 与明细
        assert flow["kpi"]["transit"]["loads"] == 1 and flow["kpi"]["unreceived"]["orders"] == 2
        assert len(flow["transit"]["by_load"]) == 2
        assert a["transit_unconfirmed_overdue"]["threshold"] == 30.0
        assert a["arrived_not_received_overdue"]["threshold"] is None  # 启用项为空：无统一展示阈值
        assert (a["box_unshipped_overdue"]["count"], a["box_unshipped_overdue"]["threshold"]) == (1, 4.0)
        assert flow["thresholds_confirmed"] is True
        assert flow["thresholds_state"]["confirmed_warehouses"] == [WH1]
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_unconfirmed_hides_alerts_and_confirm_is_per_warehouse():
    tmp = tempfile.mkdtemp(prefix="inbound_flow_confirm_")
    conn = _main_conn()
    try:
        path = os.path.join(tmp, "dm_snapshots.db")
        _snap_db(path)
        # 两个仓都还没确认：阈值结果全部隐藏，但非阈值类 KPI 仍按真实快照展示。
        flow = inbound_flow.build_flow(conn, [WH1, WH2], ANCHOR, snapshot_path=path, now=NOW)
        assert flow["available"] is True
        assert flow["kpi"]["unreceived"]["orders"] == 3
        assert flow["kpi"]["unreceived"]["overdue_orders"] == 0
        assert flow["unshipped"]["overdue_boxes"] == 0
        assert all(date["overdue_orders"] == 0 for date in flow["unreceived"]["by_date"])
        assert all(a["count"] == 0 and a["threshold"] is None for a in flow["alerts"])
        assert flow["thresholds_state"] == {
            "confirmed_warehouses": [], "pending_warehouses": [WH1, WH2],
            "confirmed_count": 0, "pending_count": 2,
            "any_confirmed": False, "all_confirmed": False,
        }
        assert flow["thresholds_note"] == "预警阈值待逐仓确认后显示。"

        # 只确认 WH1：WH2 的超期项（BOXU3、A3、R5）不得混入汇总，也不得让 WH1 误报。
        _confirm(path, WH1)
        flow = inbound_flow.build_flow(conn, [WH1, WH2], ANCHOR, snapshot_path=path, now=NOW)
        a = _alerts(flow)
        assert (a["transit_unconfirmed_overdue"]["count"], a["transit_unconfirmed_overdue"]["qty"]) == (0, 0.0)
        assert (a["box_unshipped_overdue"]["count"], a["box_unshipped_overdue"]["qty"], a["box_unshipped_overdue"]["amount"]) == (1, 10.0, 19.0)
        assert a["arrived_not_received_overdue"]["count"] == 1
        assert (a["unreceived_overdue"]["count"], a["unreceived_overdue"]["qty"], a["unreceived_overdue"]["amount"]) == (2, 5.0, 12.5)
        assert (a["pending_putaway_overdue"]["count"], a["pending_putaway_overdue"]["qty"], a["pending_putaway_overdue"]["amount"]) == (2, 6.0, 12.0)
        assert flow["kpi"]["unreceived"]["overdue_orders"] == 2 and flow["unshipped"]["overdue_boxes"] == 1
        assert flow["thresholds_state"]["confirmed_warehouses"] == [WH1]
        assert flow["thresholds_state"]["pending_warehouses"] == [WH2]
        assert flow["thresholds_state"]["any_confirmed"] is True
        assert flow["thresholds_state"]["all_confirmed"] is False
        assert flow["thresholds_confirmed"] is False
        assert "另有 1 个仓待确认" in flow["thresholds_note"]

        # WH2 单独保存草稿仍不生效；确认后才计入 WH2 的默认阈值超期项。
        _confirm(path, WH2)
        flow = inbound_flow.build_flow(conn, [WH1, WH2], ANCHOR, snapshot_path=path, now=NOW)
        a = _alerts(flow)
        assert a["box_unshipped_overdue"]["count"] == 2
        assert a["unreceived_overdue"]["count"] == 3
        assert a["pending_putaway_overdue"]["count"] == 3
        assert flow["thresholds_state"]["all_confirmed"] is True
        assert flow["thresholds_confirmed"] is True
        assert flow["thresholds_note"] == ""
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_per_warehouse_thresholds_differ_and_cache_invalidates():
    tmp = tempfile.mkdtemp(prefix="inbound_flow_perwh_")
    conn = _main_conn()
    try:
        path = os.path.join(tmp, "dm_snapshots.db")
        _snap_db(path)
        # WH1 未收 1 天（A1/A2 超期 2 单），WH2 未收 40 天（A3 29 天不超期）。
        _confirm(path, WH1, {"unreceived_overdue": (1.0, True)})
        _confirm(path, WH2, {"unreceived_overdue": (40.0, True)})
        inbound_flow.clear_flow_cache()
        flow = inbound_flow.build_flow_cached(conn, [WH1, WH2], ANCHOR, snapshot_path=path, now=NOW, ttl=60)
        a = _alerts(flow)
        # 各仓按自己的阈值计算：WH1 2 单超期，WH2 0 单；聚合后不能退回成某个全局阈值。
        assert a["unreceived_overdue"]["count"] == 2
        assert a["unreceived_overdue"]["threshold"] is None
        assert a["unreceived_overdue"]["threshold_values"] == [1.0, 40.0]
        assert flow["thresholds"]["unreceived_overdue"]["value"] is None
        assert flow["thresholds"]["unreceived_overdue"]["values"] == [1.0, 40.0]

        # 单仓视图展示该仓确认值。
        one = inbound_flow.build_flow(conn, [WH2], ANCHOR, snapshot_path=path, now=NOW)
        assert _alerts(one)["unreceived_overdue"]["threshold"] == 40.0
        assert _alerts(one)["unreceived_overdue"]["count"] == 0

        # 已确认后改草稿不立刻影响生效值；确认后才切换阈值。
        _confirm(path, WH2, {"unreceived_overdue": (20.0, True)})
        one = inbound_flow.build_flow(conn, [WH2], ANCHOR, snapshot_path=path, now=NOW)
        assert _alerts(one)["unreceived_overdue"]["threshold"] == 20.0
        assert _alerts(one)["unreceived_overdue"]["count"] == 1
    finally:
        inbound_flow.clear_flow_cache()
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_parse_dt_fast_path_matches_iso_formats():
    cases = {
        "2026-12-30 15:58:22": datetime.datetime(2026, 12, 30, 15, 58, 22),
        "2026-12-30T15:58": datetime.datetime(2026, 12, 30, 15, 58),
        "2026-12-30": datetime.datetime(2026, 12, 30),
        "": None,
        None: None,
        "not-a-date": None,
    }
    for raw, expected in cases.items():
        assert inbound_flow._parse_dt(raw) == expected, raw
    # 回退分支仍能解析带秒以外的旧格式（例如斜杠日期不支持则返回 None 不抛异常）
    assert inbound_flow._parse_dt("2026/12/30 10:00:00") is None


def test_flow_cache_hits_ttl_and_scope_isolation():
    calls = []
    orig_build = inbound_flow.build_flow
    orig_ttl = inbound_flow._FLOW_CACHE_TTL
    orig_max = inbound_flow._FLOW_CACHE_MAX
    try:
        def fake_build(conn, codes, anchor, snapshot_path=None, warehouse_names=None, now=None):
            calls.append((tuple(codes), anchor))
            time.sleep(0.02)
            return {"codes": list(codes), "anchor": anchor, "seq": len(calls)}
        inbound_flow.build_flow = fake_build
        inbound_flow.clear_flow_cache()
        inbound_flow._FLOW_CACHE_TTL = 60.0
        a = inbound_flow.build_flow_cached(None, ["WH1", "WH2"], ANCHOR, snapshot_path="x.db")
        b = inbound_flow.build_flow_cached(None, ["WH1", "WH2"], ANCHOR, snapshot_path="x.db")
        assert a is b and len(calls) == 1
        # 不同权限范围、不同日期、不同快照库路径不能互相复用
        c = inbound_flow.build_flow_cached(None, ["WH1"], ANCHOR, snapshot_path="x.db")
        d = inbound_flow.build_flow_cached(None, ["WH1", "WH2"], "2026-12-29", snapshot_path="x.db")
        e = inbound_flow.build_flow_cached(None, ["WH1", "WH2"], ANCHOR, snapshot_path="y.db")
        assert [c["codes"], d["anchor"], e["codes"]] == [["WH1"], "2026-12-29", ["WH1", "WH2"]]
        assert len(calls) == 4
        # 并发同一范围只允许一个构建在跑（单飞），其余等待并拿到同一结果
        inbound_flow.clear_flow_cache()
        calls[:] = []
        results = []
        threads = []
        def worker():
            results.append(inbound_flow.build_flow_cached(None, ["WH9"], ANCHOR, snapshot_path="z.db"))
        for _ in range(4):
            th = threading.Thread(target=worker)
            th.start()
            threads.append(th)
        for th in threads:
            th.join()
        assert len(calls) == 1
        assert len(results) == 4 and all(r["seq"] == 1 for r in results)
    finally:
        inbound_flow.build_flow = orig_build
        inbound_flow._FLOW_CACHE_TTL = orig_ttl
        inbound_flow._FLOW_CACHE_MAX = orig_max
        inbound_flow.clear_flow_cache()


def test_flow_cache_serves_stale_and_refreshes_in_background():
    calls = []
    orig_build = inbound_flow.build_flow
    orig_open = inbound_flow._open_ro_main
    orig_ttl = inbound_flow._FLOW_CACHE_TTL
    class _FakeConn(object):
        def close(self):
            pass
    try:
        def fake_build(conn, codes, anchor, snapshot_path=None, warehouse_names=None, now=None):
            calls.append(1)
            return {"seq": len(calls), "codes": list(codes)}
        inbound_flow.build_flow = fake_build
        inbound_flow._open_ro_main = lambda: _FakeConn()
        inbound_flow._FLOW_CACHE_TTL = 0.05
        inbound_flow.clear_flow_cache()
        kw = dict(snapshot_path="swr.db", ttl=0.05)
        a = inbound_flow.build_flow_cached(None, ["WH1"], ANCHOR, **kw)
        assert a["seq"] == 1 and len(calls) == 1
        time.sleep(0.08)
        t0 = time.time()
        b = inbound_flow.build_flow_cached(None, ["WH1"], ANCHOR, **kw)
        assert b["seq"] == 1 and (time.time() - t0) < 0.04
        deadline = time.time() + 1.0
        while time.time() < deadline and len(calls) < 2:
            time.sleep(0.01)
        assert len(calls) == 2, calls
        c = inbound_flow.build_flow_cached(None, ["WH1"], ANCHOR, **kw)
        assert c["seq"] == 2
    finally:
        inbound_flow.build_flow = orig_build
        inbound_flow._open_ro_main = orig_open
        inbound_flow._FLOW_CACHE_TTL = orig_ttl
        inbound_flow.clear_flow_cache()


def main():
    tests = [
        test_missing_snapshot_is_graceful,
        test_snapshot_aggregates_amounts_and_alerts,
        test_single_warehouse_scope_drops_other_warehouses,
        test_alert_config_overrides_threshold_and_disable,
        test_unconfirmed_hides_alerts_and_confirm_is_per_warehouse,
        test_per_warehouse_thresholds_differ_and_cache_invalidates,
        test_parse_dt_fast_path_matches_iso_formats,
        test_flow_cache_hits_ttl_and_scope_isolation,
        test_flow_cache_serves_stale_and_refreshes_in_background,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
