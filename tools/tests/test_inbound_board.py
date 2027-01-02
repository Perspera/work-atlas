# -*- coding: utf-8 -*-
"""入库总览图稿版块（backend/domain/inbound_board.py）隔离测试：临时库，不联网。"""
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db, snapshots  # noqa: E402
from backend.domain import inbound_board  # noqa: E402

WH1 = "WMWHSE1"
ANCHOR = "2026-12-27"
NOW = "2026-12-27 19:45:00"


def _main_conn():
    conn = sqlite3.connect(":memory:")
    conn.executescript(db.SCHEMA)
    conn.executemany("INSERT INTO part_master(sku, part_name, price) VALUES (?,?,?)", [
        ("SKU-A", "前灯总成", 100.0),
        ("SKU-B", "后灯总成", 50.0),
        ("SKU-C", "小件", 10.0),
    ])
    conn.executemany("INSERT INTO zone_names(zone, display_name) VALUES (?,?)", [
        ("F", "散件区"), ("D", "保险杠区"),
    ])
    conn.executemany(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, part_name, suggest_loc, qty_recv, qty_put, "
        "recv_date, recv_time, put_date, put_time, authority, ext_no, zone_code, zone_name, order_type) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (WH1, "R1", "SKU-C", "小件", "F11-01-A01", 10, 0, "2026-12-25", "2026-12-25 09:00:00", "", "", "dm",
             "W3000001", "F", "散件区", "常规订单入库"),
            (WH1, "R2", "SKU-C", "小件", "D11-01-A01", 5, 0, "2026-12-27", "2026-12-27 10:00:00", "", "", "dm",
             "W3000002", "D", "保险杠区", "常规订单入库"),
            (WH1, "R3", "SKU-C", "小件", "F11-01-A01", 7, 7, "2026-12-27", "2026-12-27 11:00:00", "2026-12-27",
             "2026-12-27 15:00:00", "dm", "W3000003", "F", "散件区", "常规订单入库"),
        ],
    )
    conn.commit()
    return conn


def _snap_db(path, wh=WH1):
    conn = sqlite3.connect(path)
    conn.executescript(snapshots.SCHEMA)
    for ds in ("unreceived_balance", "box_status", "box_unshipped"):
        conn.execute(
            "INSERT INTO dm_snapshot_versions(dataset, warehouse_code, snapshot_at, row_count) VALUES (?,?,?,?)",
            (ds, wh, NOW, 1),
        )
    box = ("INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, confirm_status, "
           "arrival_time, sku, qty, qty_received, asn_status, snapshot_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
    rows = []
    # 整车在途 25 箱（重庆中心仓）
    for i in range(25):
        rows.append((wh, "0316707400", "B%03d" % i, "2026-12-26 13:35:00", "150****0453", "0", "",
                     "SKU-C", 1, 0, "", NOW))
    # 同车牌同中心仓 ±24h 的 1 箱 → 单箱补录
    rows.append((wh, "0316689593", "BX1", "2026-12-26 09:33:00", "150****0453", "0", "", "SKU-A", 1, 0, "", NOW))
    # 河北 1 箱无整车匹配 → 单箱独立
    rows.append((wh, "0204512885", "BX2", "2026-12-25 13:19:00", "137****8900", "0", "", "SKU-A", 1, 0, "", NOW))
    # 今日已到 22 箱（12-27 08:49 到，11 小时内不超 48h）
    for i in range(22):
        rows.append((wh, "0316696831", "A%03d" % i, "2026-12-24 19:07:00", "150****0453", "1",
                     "2026-12-27 08:49:00", "SKU-C", 1, 0, "5", NOW))
    # 已到未收：12-13 11:42 到，未收 1 件；ASN 状态 5 仍应预警
    rows.append((wh, "0102706623", "AO1", "2026-12-10 11:00:00", "137****0046", "1", "2026-12-13 11:42:00",
                 "SKU-A", 1, 0, "5", NOW))
    # ASN 已完成（9）/已关闭（11）的已到未收箱不应进入预警
    rows.append((wh, "0102706623", "AO9", "2026-12-10 11:00:00", "137****0046", "1", "2026-12-13 11:42:00",
                 "SKU-A", 1, 0, "9", NOW))
    rows.append((wh, "0102706623", "AO11", "2026-12-10 11:00:00", "137****0046", "1", "2026-12-13 11:42:00",
                 "SKU-A", 1, 0, "11", NOW))
    # 在途超期未确认：OU1/OU3 仅 1 箱（小载不计），OU2 为超 10 天的 4 箱整车（应计 1 车）
    rows.append((wh, "W10000055824", "OU1", "2026-12-16 15:42:00", "", "0", "", "SKU-C", 1, 0, "", NOW))
    for suffix in ("A", "B", "C", "D"):
        rows.append((wh, "0316501849", "OU2" + suffix, "2026-12-02 13:38:00", "152****8348", "0", "",
                     "SKU-C", 1, 0, "", NOW))
    rows.append((wh, "0102698381", "OU3", "2026-12-03 14:16:00", "137****0046", "0", "", "SKU-C", 1, 0, "", NOW))
    conn.executemany(box, rows)
    conn.executemany(
        "INSERT INTO dm_unreceived_balance(warehouse_code, asn_no, sku, asn_type, ext_prefix, entry_dt, "
        "qty_expected, qty_received, asn_status, ext_no, box_count, load_count, qty_open, snapshot_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (wh, "A1", "SKU-A", "01", "W3", "2026-12-10 08:00:00", 10, 6, "5", "W3000001", 3, 1, 4, NOW),
            (wh, "A2", "SKU-B", "04", "", "2026-12-26 09:00:00", 2, 0, "0", "", None, None, 2, NOW),
            (wh, "A3", "SKU-A", "01", "20", "2026-12-05 09:00:00", 3, 1, "11", "2000000003", 2, 1, 2, NOW),
            (wh, "A4", "SKU-A", "01", "W3", "2026-12-01 09:00:00", 5, 0, "9", "W3000009", 1, 1, 5, NOW),
        ],
    )
    conn.executemany("INSERT INTO dm_box_unshipped VALUES (?,?,?,?,?,?,?,?,?)", [
        (wh, "2026-12-18", "WMS1", "", "SKU-A", 1, "W3000001", "", NOW),    # 重庆中心仓，超期
        (wh, "2026-12-23", "WMS2", "", "SKU-B", 1, "171000002", "", NOW),   # 南京中心仓，超期
        (wh, "2026-12-26", "WMS3", "", "SKU-B", 1, "171000003", "", NOW),   # 未超期
    ])
    conn.commit()
    conn.close()


def _setup():
    tmp = tempfile.mkdtemp(prefix="ob_test_")
    path = os.path.join(tmp, "dm_snapshots.db")
    _snap_db(path)
    return _main_conn(), path, tmp


def _confirm(path, wh=WH1, overrides=None):
    """确认一个仓的阈值；overrides=[(alert_key, value, unit, enabled)] 可选覆盖单项。"""
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO dm_alert_confirmations(warehouse_code, confirmed_at, confirmed_by, "
        "confirmed_by_name, revision) VALUES (?,?,?,?,?)", (wh, NOW, "tester", "测试员", 1))
    for key, value, unit, enabled in (overrides or []):
        conn.execute(
            "INSERT OR REPLACE INTO dm_alert_active(warehouse_code, alert_key, threshold_value, threshold_unit, "
            "enabled, updated_at) VALUES (?,?,?,?,?,?)", (wh, key, value, unit, enabled, NOW))
    conn.commit()
    conn.close()


def test_empty_when_no_snapshot():
    main = _main_conn()
    out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path="/nonexistent/dm_snapshots.db")
    assert out["available"] is False
    assert out["alerts"] == []
    assert out["kpi"]["transit"]["loads"] == 0
    assert out["kpi"]["tomorrow"]["eta_date"] == "2026-12-28"
    out2 = inbound_board.build_board(main, [], ANCHOR, now=NOW, snapshot_path="/nonexistent/dm_snapshots.db")
    assert out2["available"] is False


def test_transit_arrived_and_load_types():
    main, path, _ = _setup()
    out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    assert out["available"] is True
    assert out["snapshot_at"] == NOW
    # 在途：2 车次（整车 + 单箱独立）+ 1 单箱补录 = 3 装载单
    kpi = out["kpi"]["transit"]
    assert (kpi["loads"], kpi["load_groups"], kpi["boxes"]) == (2, 3, 27)
    assert abs(kpi["amount"] - 450.0) < 1e-6
    centers = {row["center_name"]: row for row in out["transit"]["by_center"]}
    cq = centers["重庆中心仓"]
    assert (cq["loads"], cq["supplement"], cq["load_groups"], cq["boxes"], cq["skus"]) == (1, 1, 2, 26, 2)
    hb = centers["河北中心仓"]
    assert (hb["loads"], hb["supplement"], hb["load_groups"], hb["boxes"]) == (1, 0, 1, 1)
    loads = {row["load_id"]: row for row in out["transit"]["by_load"]}
    assert loads["0316707400"]["type"] == "整车"
    assert loads["0316689593"]["type"] == "单箱补录"
    assert "0316707400" in loads["0316689593"]["same_whole"]
    assert loads["0204512885"]["type"] == "单箱独立"
    # 今日已到
    arrived = out["kpi"]["arrived_today"]
    assert (arrived["loads"], arrived["load_groups"], arrived["boxes"], arrived["qty"]) == (1, 1, 22, 22)
    assert abs(arrived["amount"] - 220.0) < 1e-6
    assert out["arrived_today"]["by_load"][0]["load_id"] == "0316696831"
    assert out["arrived_today"]["by_load"][0]["arrival_time"] == "2026-12-27 08:49:00"


def test_alerts_and_details():
    main, path, _ = _setup()
    draft = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    # 2A：未确认的仓不返回任何基于默认草案阈值的预警结果
    assert draft["thresholds_confirmed"] is False
    assert draft["alerts"] == []
    assert draft["alert_details"] == {}
    _confirm(path)
    out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    alerts = {item["key"]: item for item in out["alerts"]}
    assert len(out["alerts"]) == 5
    # 已确认但未单独配置的预警沿用设计稿默认值
    assert out["thresholds_confirmed"] is True
    assert alerts["transit_unconfirmed_overdue"]["threshold"] == 10
    assert alerts["box_unshipped_overdue"]["threshold"] == 4
    assert alerts["arrived_not_received_overdue"]["threshold"] == 48
    assert alerts["unreceived_overdue"]["threshold"] == 15
    assert alerts["pending_putaway_overdue"]["threshold"] == 2

    transit = alerts["transit_unconfirmed_overdue"]
    assert (transit["count"], transit["unit"]) == (1, "车")
    dist = {item["name"]: item["count"] for item in transit["distribution"]}
    assert dist == {"重庆": 1}
    assert transit["earliest_date"] == "2026-12-02"
    td = out["alert_details"]["transit_unconfirmed_overdue"]
    assert (td["total"]["loads"], td["total"]["boxes"]) == (1, 4)

    load = alerts["box_unshipped_overdue"]
    assert (load["count"], load["unit"]) == (2, "箱")
    assert load["orders"] == 2
    assert abs(load["amount"] - 150.0) < 1e-6
    assert load["earliest_date"] == "2026-12-18"
    assert load["max_waited_days"] == 9

    arrived = alerts["arrived_not_received_overdue"]
    assert (arrived["count"], arrived["unit"]) == (1, "车")
    assert arrived["lines"] is None
    assert out["alert_details"]["arrived_not_received_overdue"]["total"]["boxes"] == 1
    assert abs(arrived["amount"] - 100.0) < 1e-6
    assert arrived["earliest_date"] == "2026-12-13"
    assert [r["box_no"] for r in out["alert_details"]["arrived_not_received_overdue"]["rows"]] == ["AO1"]

    unreceived = alerts["unreceived_overdue"]
    assert (unreceived["count"], unreceived["unit"]) == (1, "单")
    assert unreceived["lines"] == 1
    assert abs(unreceived["amount"] - 400.0) < 1e-6
    assert unreceived["earliest_date"] == "2026-12-10"

    unput = alerts["pending_putaway_overdue"]
    assert (unput["count"], unput["unit"]) == (1, "行")
    assert abs(unput["amount"] - 100.0) < 1e-6
    assert out["alert_details"]["pending_putaway_overdue"]["total"]["orders"] == 1
    unput_row = out["alert_details"]["pending_putaway_overdue"]["rows"][0]
    assert unput_row["zone_name"] == "散件区" and unput_row["zone_code"] == "F"
    assert unput_row["ext_no"] == "W3000001"
    unrec_rows = out["alert_details"]["unreceived_overdue"]["rows"]
    unrec = {r["asn_no"]: r for r in unrec_rows}
    assert (unrec["A1"]["ext_no"], unrec["A1"]["asn_status"], unrec["A1"]["box_count"], unrec["A1"]["load_count"]) == (
        "W3000001", "5", 3.0, 1.0)


def test_unreceived_unshipped_and_daily():
    main, path, _ = _setup()
    _confirm(path)
    out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    total = out["kpi"]["unreceived"]
    assert (total["orders"], total["lines"], total["qty"]) == (2, 2, 6)
    assert abs(total["amount"] - 500.0) < 1e-6
    assert (total["boxes"], total["loads"]) == (3, 1)
    by_source = {row["source_name"]: row for row in out["unreceived"]["by_source"]}
    assert by_source["重庆中心仓"]["orders"] == 1
    assert (by_source["重庆中心仓"]["boxes"], by_source["重庆中心仓"]["loads"]) == (3, 1)
    assert by_source["重庆长安（SR订单入库）"]["qty"] == 2
    assert by_source["重庆长安（SR订单入库）"]["boxes"] is None
    # ASN 状态 9/11 的 A4/A3 已剔除，不再出现在来源与按日期汇总
    assert "重庆长安（订单入库）" not in by_source
    assert out["unreceived"]["by_source"] and "loads" in out["unreceived"]["by_source"][0]
    by_date = {row["entry_date"]: row for row in out["unreceived"]["by_date"]}
    assert "2026-12-05" not in by_date and "2026-12-01" not in by_date
    assert by_date["2026-12-10"]["overdue"] is True
    assert by_date["2026-12-10"]["asn_nos"] == ["A1"]
    assert by_date["2026-12-26"]["overdue"] is False

    us = out["kpi"]["unshipped"]
    assert (us["boxes"], us["lines"], us["qty"], us["orders"]) == (3, 3, 3, 3)
    assert abs(us["amount"] - 200.0) < 1e-6
    assert us["earliest"] == "2026-12-18"
    us_src = {row["source_name"]: row for row in out["unshipped"]["by_source"]}
    assert us_src["重庆中心仓"]["boxes"] == 1
    assert us_src["南京中心仓"]["boxes"] == 2

    daily = out["daily"]
    assert len(daily) == 27
    assert daily[0]["biz_date"] == "2026-12-01"
    last = daily[-1]
    assert (last["biz_date"], last["receive_lines"], last["putaway_lines"]) == ("2026-12-27", 2, 1)
    assert abs(last["receive_amount"] - 120.0) < 1e-6
    assert abs(last["putaway_amount"] - 70.0) < 1e-6

    # 本月至今已收 vs 已上架（按来源库房，外部单号前缀映射）
    rbs = {row["source_name"]: row for row in out["received_by_source"]}
    cq = rbs["重庆中心仓"]
    assert (cq["recv_qty"], cq["put_qty"], cq["pending_qty"]) == (22, 7, 15)
    assert abs(cq["put_rate"] - 31.82) < 1e-6
    assert abs(cq["recv_amount"] - 220.0) < 1e-6
    assert abs(cq["put_amount"] - 70.0) < 1e-6


def test_tomorrow_kpi_and_confirmed_threshold_override():
    main, path, _ = _setup()
    main.execute(
        "INSERT INTO inbound_load_eta(warehouse_code, load_id, eta_date, eta_half, updated_by, updated_at) "
        "VALUES (?,?,?,?,?,?)", (WH1, "0316707400", "2026-12-28", "上午", "tester", NOW))
    main.commit()
    out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    tomorrow = out["kpi"]["tomorrow"]
    assert tomorrow["eta_date"] == "2026-12-28"
    assert (tomorrow["loads"], tomorrow["boxes"], tomorrow["qty"]) == (1, 25, 25)
    assert abs(tomorrow["amount"] - 250.0) < 1e-6
    row = out["transit"]["by_load"][0]
    eta_rows = {r["load_id"]: r for r in out["transit"]["by_load"]}
    assert (eta_rows["0316707400"]["eta_date"], eta_rows["0316707400"]["eta_half"]) == ("2026-12-28", "上午")
    assert row is not None

    # 未确认时全部预警隐藏
    assert out["alerts"] == []
    assert out["thresholds_confirmed"] is False
    # 确认阈值生效后：在途超期阈值调到 30 天 → 3 车全部不超期
    _confirm(path, overrides=[("transit_unconfirmed_overdue", 30, "天", 1)])
    out2 = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    alerts = {item["key"]: item for item in out2["alerts"]}
    assert out2["thresholds_confirmed"] is True
    assert alerts["transit_unconfirmed_overdue"]["threshold"] == 30
    assert alerts["transit_unconfirmed_overdue"]["count"] == 0
    # 未单独配置的预警沿用默认值
    assert alerts["unreceived_overdue"]["threshold"] == 15
    assert alerts["unreceived_overdue"]["count"] == 1


def test_order_type_whitelist_canonical_and_source():
    main, path, _ = _setup()
    _confirm(path)
    rows = [
        # 非 01/04 类型：不计入任何板块
        (WH1, "X-RETAIL", "SKU-A", "前灯总成", "F11-01-A01", 100, 0, "2026-12-27",
         "2026-12-27 08:00:00", "", "", "dm", "W3999999", "F", "散件区", "零售入库", None, None),
        # 同业务键 legacy + dm 重叠：只算 dm 一份
        (WH1, "DUP", "SKU-A", "前灯总成", "F11-01-A02", 50, 0, "2026-12-27",
         "2026-12-27 08:30:00", "", "", "legacy", "W3000004", "F", "散件区", "常规订单入库", "B1", "L1"),
        (WH1, "DUP", "SKU-A", "前灯总成", "F11-01-A02", 50, 10, "2026-12-27",
         "2026-12-27 08:30:00", "2026-12-27 10:00:00", "2026-12-27", "dm", "W3000004", "F", "散件区",
         "常规订单入库", "B1", "L1"),
        # 来源映射：SR订单入库 / 常规订单入库 + 外部单号前缀 20
        (WH1, "SR1", "SKU-A", "前灯总成", "F11-01-A03", 1, 1, "2026-12-27",
         "2026-12-27 09:00:00", "2026-12-27 09:30:00", "2026-12-27", "dm", "2000000001", "F", "散件区",
         "SR订单入库", "B2", "L2"),
        (WH1, "CG1", "SKU-A", "前灯总成", "F11-01-A04", 1, 0, "2026-12-27",
         "2026-12-27 09:10:00", "", "", "dm", "2000000002", "F", "散件区",
         "常规订单入库", "B3", "L3"),
    ]
    for r in rows:
        main.execute(
            "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, part_name, suggest_loc, qty_recv, qty_put, "
            "recv_date, recv_time, put_date, put_time, authority, ext_no, zone_code, zone_name, order_type, "
            "batch_no, lpn) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            r,
        )
    main.commit()
    out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
    # 每日趋势：基准 12-27 收货 2 行 + 去重后的 DUP(dm) + SR1 + CG1 = 5；零售行与 legacy 重复不计
    last = out["daily"][-1]
    assert last["biz_date"] == "2026-12-27", last
    assert last["receive_lines"] == 5, last
    assert abs(last["receive_qty"] - 64) < 1e-6, last
    rbs = {row["source_name"]: row for row in out["received_by_source"]}
    assert "重庆长安（SR订单入库）" in rbs, rbs
    assert rbs["重庆长安（SR订单入库）"]["recv_qty"] == 1 and rbs["重庆长安（SR订单入库）"]["put_rate"] == 100.0, rbs
    assert "重庆长安（订单入库）" in rbs, rbs
    assert rbs["重庆长安（订单入库）"]["recv_qty"] == 1 and rbs["重庆长安（订单入库）"]["pending_qty"] == 1, rbs
    assert rbs["重庆中心仓"]["recv_qty"] == 72 and rbs["重庆中心仓"]["put_qty"] == 17, rbs
    assert all("零售" not in key and "其他（W3" not in key for key in rbs), rbs


def test_routes_registered():
    from api import routes
    triples = {(row[0], row[1], row[2]) for row in routes.ROUTES}
    assert ("GET", r"^/api/inbound/board$", "api_inbound_board") in triples
    assert ("POST", r"^/api/inbound/load-eta$", "api_inbound_load_eta") in triples


def test_old_snapshot_without_box_asn_status_column():
    """升级前快照库没有 dm_box_status.asn_status：看板只读兜底不报错，迁移后补列。"""
    main, path, tmp = _setup()
    try:
        sc = sqlite3.connect(path)
        # 模拟升级前快照表结构（无 asn_status 列）
        sc.executescript(
            "ALTER TABLE dm_box_status RENAME TO dm_box_status_new;"
            "CREATE TABLE dm_box_status ("
            " warehouse_code TEXT NOT NULL, load_id TEXT, box_no TEXT NOT NULL, load_time TEXT,"
            " plate_no TEXT, confirm_status TEXT, arrival_time TEXT, sku TEXT NOT NULL,"
            " qty REAL NOT NULL DEFAULT 0, qty_received REAL NOT NULL DEFAULT 0,"
            " snapshot_at TEXT NOT NULL, PRIMARY KEY (warehouse_code, box_no, sku));"
            "INSERT INTO dm_box_status SELECT warehouse_code, load_id, box_no, load_time, plate_no,"
            " confirm_status, arrival_time, sku, qty, qty_received, snapshot_at FROM dm_box_status_new;"
            "DROP TABLE dm_box_status_new;"
        )
        sc.commit()
        sc.close()
        _confirm(path)
        out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
        assert out["available"] is True
        # 老库状态未知：已到未收明细暂不预警（无法确认 ASN 是否已完成），不因缺列报错
        rows = out["alert_details"]["arrived_not_received_overdue"]["rows"]
        assert rows == []
        # 未收表本就有 asn_status 列（老快照也有），9/11 仍应剔除
        assert out["kpi"]["unreceived"]["orders"] == 2

        snapshots.ensure_schema(path)
        sc = sqlite3.connect(path)
        try:
            cols = {r[1] for r in sc.execute("PRAGMA table_info(dm_box_status)")}
        finally:
            sc.close()
        assert "asn_status" in cols
        assert "asn_open_qty" in cols
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_arrived_unknown_asn_status_and_none_skipped():
    """已到未收：ASN 状态未知或源 ASN 无匹配（NONE）均不预警。"""
    main, path, tmp = _setup()
    try:
        sc = sqlite3.connect(path)
        sc.execute("UPDATE dm_box_status SET asn_status = NULL WHERE box_no = 'AO1'")
        sc.execute(
            "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, confirm_status, "
            "arrival_time, sku, qty, qty_received, asn_status, snapshot_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (WH1, "0102706623", "AON", "2026-12-10 11:00:00", "137****0046", "1",
             "2026-12-13 11:42:00", "SKU-A", 1, 0, "NONE", NOW),
        )
        sc.commit()
        sc.close()
        _confirm(path)
        out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
        rows = out["alert_details"]["arrived_not_received_overdue"]["rows"]
        assert rows == []
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_arrived_requires_open_asn_detail():
    """已到未收按 ASN 未收明细核实：无开放未收行的全收箱不预警；ASN_OPEN_QTY 优先于兜底。"""
    main, path, tmp = _setup()
    try:
        sc = sqlite3.connect(path)
        sc.execute("DELETE FROM dm_box_status WHERE box_no IN ('AO1','AO9','AO11')")
        insert = (
            "INSERT INTO dm_box_status(warehouse_code, load_id, box_no, load_time, plate_no, confirm_status, "
            "arrival_time, sku, qty, qty_received, asn_status, asn_open_qty, snapshot_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        sc.executemany(insert, [
            # 状态 5 但该 SKU 在未收结余中无开放行（旧快照兜底）→ 实际已收完，不预警
            (WH1, "0102706623", "AOF", "2026-12-10 11:00:00", "137****0046", "1",
             "2026-12-13 11:42:00", "SKU-C", 1, 0, "5", None, NOW),
            # 新快照明确 ASN 未收结余为 0 → 不预警
            (WH1, "0102706623", "AOO", "2026-12-10 11:00:00", "137****0046", "1",
             "2026-12-13 11:42:00", "SKU-C", 1, 0, "5", 0, NOW),
            # 新快照明确 ASN 未收结余 > 0 → 即使未收结余表暂无该行也预警
            (WH1, "0102706623", "AOO1", "2026-12-10 11:00:00", "137****0046", "1",
             "2026-12-13 11:42:00", "SKU-C", 1, 0, "5", 2, NOW),
        ])
        sc.commit()
        sc.close()
        _confirm(path)
        out = inbound_board.build_board(main, [WH1], ANCHOR, now=NOW, snapshot_path=path)
        arrived = out["alert_details"]["arrived_not_received_overdue"]
        assert [r["box_no"] for r in arrived["rows"]] == ["AOO1"]
        assert arrived["total"]["boxes"] == 1
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    tests = [
        test_empty_when_no_snapshot,
        test_transit_arrived_and_load_types,
        test_alerts_and_details,
        test_unreceived_unshipped_and_daily,
        test_tomorrow_kpi_and_confirmed_threshold_override,
        test_order_type_whitelist_canonical_and_source,
        test_routes_registered,
        test_old_snapshot_without_box_asn_status_column,
        test_arrived_unknown_asn_status_and_none_skipped,
        test_arrived_requires_open_asn_detail,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("PASS", fn.__name__)
        except Exception:
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print("ALL PASS (%d)" % (len(tests) - failed) if not failed else "FAILED (%d/%d)" % (failed, len(tests)))
    sys.exit(1 if failed else 0)
