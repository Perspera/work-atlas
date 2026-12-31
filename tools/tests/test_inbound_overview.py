# -*- coding: utf-8 -*-
"""M6 入库总览只读聚合隔离测试（临时 SQLite，不联网、不碰正式库）。"""
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import auth, db, perms  # noqa: E402
from backend.domain import inbound_overview  # noqa: E402
from backend.settlement import facts_inbound  # noqa: E402

D = "2026-12-29"
D1 = "2026-12-28"
WH1 = "WMWHSE1"
WH2 = "WMWHSE8"
WH3 = "WMWHSE16"
WH4 = "WMWHSE2"


def _make_db(tmp):
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    for code, name, branch, priority, enabled in (
        (WH1, "广州", 1, 1, 1),
        (WH2, "贵州", 1, 2, 1),
        (WH3, "四川", 2, 3, 1),
        (WH4, "辽宁", 1, 4, 0),
    ):
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, branch_id, priority, enabled) VALUES (?,?,?,?,?,?)",
            (code, name, code, branch, priority, enabled),
        )
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 2.5)")
    rows = [
        # wh, recv_no, part, qty_recv, qty_put, recv_date, put_date, supplier, recv_person, put_person
        (WH1, "R1", "A1", 10, 6, D, D, "S1", "张三", "李四"),
        (WH1, "R2", "A1", 4, None, D, None, "S1", "张三", ""),
        (WH1, "R3", "A1", 8, 8, D1, D1, "S2", "王五", "王五"),
        (WH2, "R1", "A1", 5, 5, D, D, "S3", "赵六", "赵六"),
        (WH3, "R1", "A1", 100, 90, D, D, "S4", "钱七", "钱七"),
        (WH4, "R1", "A1", 1000, 1000, D, D, "S5", "孙八", "孙八"),
    ]
    for r in rows:
        conn.execute(
            "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, put_date, "
            "supplier, recv_person, put_person, order_type) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            r + ("常规订单入库",),
        )
    conn.commit()
    return conn


def _metrics(**kw):
    base = {
        "receive_lines": 0, "receive_qty": 0.0, "receive_amount": 0.0,
        "putaway_lines": 0, "putaway_qty": 0.0, "putaway_amount": 0.0,
        "receive_orders": 0, "putaway_orders": 0, "suppliers": 0, "parts": 0,
    }
    base.update(kw)
    return base


def _set_state(conn, wh, day, revision, status="settled", finalized_at=None, finalized_by=None):
    conn.execute(
        "INSERT INTO settle_state(warehouse_code, biz_date, current_revision, status, "
        "finalized_at, finalized_by, updated_at) VALUES (?,?,?,?,?,?,?)",
        (wh, day, revision, status, finalized_at, finalized_by, "2026-12-30 01:30:00"),
    )


def _users(conn):
    admin = auth.create_user(conn, "admin", "管理员", "x", role="admin")
    u1 = auth.create_user(conn, "u1", "广州用户", "x", role="viewer")
    conn.execute("UPDATE users SET branch_id=1 WHERE id=?", (u1,))
    u2 = auth.create_user(conn, "u2", "未绑定用户", "x", role="viewer")
    conn.commit()
    return conn.execute("SELECT * FROM users WHERE id=?", (admin,)).fetchone(), \
        conn.execute("SELECT * FROM users WHERE id=?", (u1,)).fetchone(), \
        conn.execute("SELECT * FROM users WHERE id=?", (u2,)).fetchone()


def _seed_facts(conn):
    # wh1 当日两个 revision（只能取最大）、wh1 前一日、wh2 当日、wh3 当日、wh4 当日（停用仓不应出现）
    facts_inbound.store_inbound_day(conn, WH1, D, 1, _metrics(receive_lines=999, receive_qty=999, receive_amount=999))
    facts_inbound.store_inbound_day(conn, WH1, D, 2, _metrics(
        receive_lines=2, receive_qty=14, receive_amount=35.0, receive_orders=2, suppliers=1, parts=1,
        putaway_lines=1, putaway_qty=6, putaway_amount=15.0, putaway_orders=1,
    ))
    facts_inbound.store_inbound_day(conn, WH1, D1, 1, _metrics(
        receive_lines=1, receive_qty=8, receive_amount=20.0, putaway_lines=1, putaway_qty=8, putaway_amount=20.0,
        receive_orders=1, putaway_orders=1, suppliers=1, parts=1,
    ))
    facts_inbound.store_inbound_day(conn, WH2, D, 1, _metrics(
        receive_lines=1, receive_qty=5, receive_amount=12.5, receive_orders=1, putaway_lines=1, putaway_qty=5,
        putaway_amount=12.5, putaway_orders=1, suppliers=1, parts=1,
    ))
    facts_inbound.store_inbound_day(conn, WH3, D, 1, _metrics(
        receive_lines=1, receive_qty=100, receive_amount=250.0, receive_orders=1, putaway_lines=1, putaway_qty=90,
        putaway_amount=225.0, putaway_orders=1, suppliers=1, parts=1,
    ))
    facts_inbound.store_inbound_day(conn, WH4, D, 1, _metrics(receive_lines=1000, receive_qty=1000, receive_amount=2500.0))
    # 账本指向各仓的当前版本；旧 revision 仍在库中，但读侧不得自行取 MAX(revision)。
    _set_state(conn, WH1, D, 2)
    _set_state(conn, WH1, D1, 1)
    _set_state(conn, WH2, D, 1)
    _set_state(conn, WH3, D, 1)
    conn.commit()


def test_admin_overview_latest_revision_and_live():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        admin, _, _ = _users(conn)
        _seed_facts(conn)
        payload = inbound_overview.overview(conn, dict(admin), days=2, anchor_date=D)
        # 总部：全部启用仓（wh1/wh2/wh3），停用 wh4 不计
        assert payload["scope"]["warehouse_codes"] == [WH1, WH2, WH3], payload["scope"]
        assert payload["anchor_date"] == D and payload["date_from"] == D1 and payload["days"] == 2
        # 当日实时值直接来自源表（不是事实行）
        live = payload["live"]
        # wh1 当日 2 行 + wh2 1 行 + wh3 1 行 = 4 行
        assert live["receive_lines"] == 4, live
        assert live["receive_qty"] == 10 + 4 + 5 + 100, live
        assert live["receive_amount"] == 35.0 + 12.5 + 250.0, live
        assert live["putaway_lines"] == 3, live  # wh1 6 + wh2 5 + wh3 90 各 1 行
        assert live["putaway_qty"] == 6 + 5 + 90, live
        # 当日事实：每仓取最大 revision，旧 revision 的 999 不得混入
        ft = payload["fact_today"]
        assert ft is not None and ft["warehouses"] == 3, ft
        assert ft["receive_lines"] == 2 + 1 + 1, ft
        assert ft["receive_qty"] == 14 + 5 + 100, ft
        assert ft["putaway_qty"] == 6 + 5 + 90, ft
        assert ft["provisional"] == 3 and ft["finalized"] == 0, ft
        # 每日趋势：日期升序补齐，缺数据日为 0
        assert [d["biz_date"] for d in payload["daily"]] == [D1, D], payload["daily"]
        day1, day2 = payload["daily"]
        assert day1["receive_qty"] == 8 and day1["warehouses"] == 1, day1
        assert day2["receive_qty"] == 14 + 5 + 100 and day2["warehouses"] == 3, day2
        assert payload["period"]["receive_lines"] == 1 + 2 + 1 + 1, payload["period"]
        # 按仓列表：启用仓全给，停用仓不出现；顺序按 priority
        codes = [w["warehouse_code"] for w in payload["warehouses"]]
        assert codes == [WH1, WH2, WH3], codes
        w1 = payload["warehouses"][0]
        assert w1["fact_revision"] == 2 and w1["fact_status"] == "provisional", w1
        assert w1["fact"]["receive_qty"] == 14 and w1["live"]["receive_qty"] == 14, w1
        w2 = payload["warehouses"][1]
        assert w2["fact"]["receive_qty"] == 5 and w2["live"]["receive_qty"] == 5, w2
        # 金额原始单位是元
        assert payload["amount_unit"] == "yuan"
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_branch_scope_and_selected_warehouse():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        _, u1, u2 = _users(conn)
        _seed_facts(conn)
        payload = inbound_overview.overview(conn, dict(u1), days=2, anchor_date=D)
        assert payload["scope"]["warehouse_codes"] == [WH1, WH2], payload["scope"]
        # 分公司用户不能看到 wh3（四川），也不能看到停用的 wh4
        assert [w["warehouse_code"] for w in payload["warehouses"]] == [WH1, WH2]
        assert payload["fact_today"]["receive_lines"] == 2 + 1
        # 顶栏选中仓：只保留该仓
        selected = dict(u1)
        selected["selected_warehouse"] = WH2
        payload2 = inbound_overview.overview(conn, selected, days=2, anchor_date=D)
        assert payload2["scope"]["warehouse_codes"] == [WH2], payload2["scope"]
        assert [w["warehouse_code"] for w in payload2["warehouses"]] == [WH2]
        assert payload2["fact_today"]["receive_qty"] == 5
        # 未绑定分公司：什么都看不到，仍返回完整骨架
        payload3 = inbound_overview.overview(conn, dict(u2), days=2, anchor_date=D)
        assert payload3["scope"]["warehouse_codes"] == []
        assert payload3["warehouses"] == [] and payload3["fact_today"] is None
        assert payload3["live"]["receive_lines"] == 0 and payload3["live"]["receive_qty"] == 0.0
        assert len(payload3["daily"]) == 2 and all(d["warehouses"] == 0 for d in payload3["daily"])
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_people_latest_revision_per_warehouse():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        admin, _, _ = _users(conn)
        facts_inbound.store_inbound_person_day(conn, WH1, D, 1, [
            {"person": "张三", "role": "receive", "rows": 99, "hours_auto": 9.0, "hours_used": 9.0, "amount": 9.0},
        ])
        facts_inbound.store_inbound_person_day(conn, WH1, D, 2, [
            {"person": "张三", "role": "receive", "rows": 5, "hours_auto": 1.25, "hours_used": 1.5, "amount": 0.35},
            {"person": "李四", "role": "putaway", "rows": 3, "hours_auto": 0.75, "hours_used": 0.75, "amount": 0.15},
        ])
        facts_inbound.store_inbound_person_day(conn, WH2, D, 1, [
            {"person": "赵六", "role": "receive", "rows": 2, "hours_auto": 0.5, "hours_used": 0.5, "amount": 0.10},
        ])
        # 另一天的人日事实不应混入当日
        facts_inbound.store_inbound_person_day(conn, WH1, D1, 1, [
            {"person": "王五", "role": "receive", "rows": 8, "hours_auto": 2.0, "hours_used": 2.0, "amount": 1.0},
        ])
        # 高 revision 但未推进账本的孤儿事实行不得被读到。
        facts_inbound.store_inbound_person_day(conn, WH1, D, 3, [
            {"person": "孤儿", "role": "receive", "rows": 999, "hours_auto": 99.0, "hours_used": 99.0, "amount": 99.0},
        ])
        _set_state(conn, WH1, D, 2)
        _set_state(conn, WH2, D, 1)
        conn.commit()
        payload = inbound_overview.overview(conn, dict(admin), days=2, anchor_date=D)
        people = payload["people"]
        assert len(people) == 3, people  # 张三/李四 + 赵六；不含昨天王五、不含旧 revision 99 行
        by_key = {(p["warehouse_code"], p["person"], p["role"]): p for p in people}
        assert by_key[(WH1, "张三", "receive")]["rows"] == 5
        assert by_key[(WH1, "张三", "receive")]["hours_used"] == 1.5
        assert by_key[(WH1, "李四", "putaway")]["rows"] == 3
        summary = payload["people_summary"]
        assert summary["receive"]["rows"] == 5 + 2, summary
        assert summary["receive"]["hours_used"] == 1.5 + 0.5, summary
        assert summary["putaway"]["rows"] == 3 and summary["putaway"]["hours_used"] == 0.75, summary
        # 人效随仓库范围收窄
        u1 = conn.execute("SELECT * FROM users WHERE username='u1'").fetchone()
        payload_branch = inbound_overview.overview(conn, dict(u1), days=2, anchor_date=D)
        assert [(p["warehouse_code"], p["person"], p["role"]) for p in payload_branch["people"]] == [
            (WH1, "李四", "putaway"), (WH1, "张三", "receive"), (WH2, "赵六", "receive")
        ], payload_branch["people"]
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_read_uses_settle_state_current_revision_and_status():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        admin, _, _ = _users(conn)
        _seed_facts(conn)
        # 新 revision 已写入 facts 但 settle_state 尚未推进（如 running/failed）：旧当前版本仍须可读。
        facts_inbound.store_inbound_day(conn, WH1, D, 3, _metrics(receive_lines=777, receive_qty=777, receive_amount=777.0))
        conn.execute(
            "UPDATE settle_state SET status='finalized', finalized_at=?, finalized_by=? "
            "WHERE warehouse_code=? AND biz_date=?",
            ("2026-12-31 02:00:00", "admin", WH2, D),
        )
        conn.commit()
        payload = inbound_overview.overview(conn, dict(admin), days=2, anchor_date=D)
        w1 = next(w for w in payload["warehouses"] if w["warehouse_code"] == WH1)
        w2 = next(w for w in payload["warehouses"] if w["warehouse_code"] == WH2)
        assert w1["fact_revision"] == 2 and w1["fact_status"] == "provisional", w1
        assert w1["fact"]["receive_qty"] == 14, w1
        assert w2["fact_revision"] == 1 and w2["fact_status"] == "finalized", w2
        ft = payload["fact_today"]
        assert ft["provisional"] == 2 and ft["finalized"] == 1, ft
        assert ft["statuses"].get("finalized") == 1, ft
        assert ft["receive_qty"] == 14 + 5 + 100, ft
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_validation_and_permissions_registered():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        admin, _, _ = _users(conn)
        for bad in ("2026/12/29", "2026-02-30", "x"):
            try:
                inbound_overview.overview(conn, dict(admin), days=7, anchor_date=bad)
            except ValueError:
                pass
            else:
                raise AssertionError("非法日期应报 ValueError: %r" % (bad,))
        # 新页权限点已登记，viewer 预设也包含；NEW_PERMISSION_GRANTS 覆盖已有授权
        assert "page.inbound" in perms.PERM_CODES
        assert "page.inbound" in perms.PRESETS["viewer"]
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_hourly_and_month_to_date_live_scope():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        admin, _, _ = _users(conn)
        _seed_facts(conn)
        # 给隔离库里的行补上秒级时间：当日统一 09 时，前一日 09 时（不应混进当日分时）
        conn.execute(
            "UPDATE inbound_lines SET recv_time = recv_date || ' 09:00:00', "
            "put_time = CASE WHEN put_date IS NULL THEN NULL ELSE put_date || ' 09:00:00' END"
        )
        # 非法小时/空时间行不得让计算报错，也不得分到任何小时桶
        conn.execute(
            "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, put_date, "
            "recv_time, put_time, order_type) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (WH1, "RX", "A1", 7, 3, D, D, "2026-12-29 XX:00:00", None, "常规订单入库"),
        )
        conn.commit()
        payload = inbound_overview.overview(conn, dict(admin), days=2, anchor_date=D)
        hourly = payload["hourly"]
        assert len(hourly) == 24 and [h["hour"] for h in hourly] == list(range(24))
        # 09 时：wh1 当日 R1/R2 + wh2 + wh3；停用 wh4、前一日 R3、非法时间行都不计
        h9 = hourly[9]
        assert h9["receive_lines"] == 4 and abs(h9["receive_qty"] - (10 + 4 + 5 + 100)) < 1e-9, h9
        assert h9["putaway_lines"] == 3 and abs(h9["putaway_qty"] - (6 + 5 + 90)) < 1e-9, h9
        assert all(h["receive_lines"] == 0 and h["putaway_lines"] == 0 for h in hourly if h["hour"] != 9)
        # 本月至今（12-01..12-29）源表口径，停用仓不计
        month = payload["month"]
        assert month["date_from"] == "2026-12-01" and month["date_to"] == D, month
        assert month["receive_lines"] == 6, month  # WH1 R1/R2/R3 + RX + WH2 + WH3
        assert abs(month["receive_qty"] - (14 + 8 + 7 + 5 + 100)) < 1e-9, month
        assert abs(month["receive_amount"] - (14 + 8 + 7 + 5 + 100) * 2.5) < 1e-9, month
        assert month["putaway_lines"] == 5, month  # WH1 R1/R3 + RX + WH2 + WH3；RX put_time 为空不影响 put_date 汇总
        assert abs(month["putaway_qty"] - (6 + 8 + 3 + 5 + 90)) < 1e-9, month
        assert abs(month["putaway_amount"] - (6 + 8 + 3 + 5 + 90) * 2.5) < 1e-9, month
        # 无可见仓：仍返回完整 24 小时桶与零值本月汇总
        u2 = conn.execute("SELECT * FROM users WHERE username='u2'").fetchone()
        empty = inbound_overview.overview(conn, dict(u2), days=2, anchor_date=D)
        assert len(empty["hourly"]) == 24 and all(h["receive_qty"] == 0 for h in empty["hourly"])
        assert empty["month"]["receive_lines"] == 0 and empty["month"]["putaway_qty"] == 0.0
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_hourly_amount_and_pending_putaway_snapshot():
    tmp = tempfile.mkdtemp(prefix="inbound_overview_")
    try:
        conn = _make_db(tmp)
        admin, u1, u2 = _users(conn)
        for zone, name in (("B", "玻璃区"), ("F", "散件区")):
            conn.execute("INSERT INTO zone_names(zone, display_name) VALUES (?,?)", (zone, name))
        rows = [
            # wh, recv_no, part, qty_recv, qty_put, recv_date, put_date, recv_time, put_time, suggest_loc, authority
            (WH1, "PR4", "A1", 5, 2, D, D, D + " 10:15:00", D + " 10:45:00", "F07-01-A01", "dm"),
            (WH1, "PR6", "A1", 4, 0, "2026-12-27", None, "2026-12-27 08:00:00", None, "UNKNOWN", "dm"),
            (WH1, "PL1", "A1", 9, 0, D, None, D + " 11:00:00", None, "F01-01", "legacy"),
            (WH1, "PF1", "A1", 6, 6, D, D, D + " 11:10:00", D + " 11:20:00", "F02-02", "dm"),
            (WH2, "PR8", "A1", 2, 0, D, None, D + " 09:30:00", None, "B01-03-A01", "dm"),
            (WH3, "PR9", "A1", 8, 3, D, D, D + " 09:40:00", D + " 10:05:00", None, "dm"),
            (WH4, "PRX", "A1", 100, 0, D, None, D + " 10:00:00", None, "F03-01", "dm"),
        ]
        for r in rows:
            conn.execute(
                "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, put_date, "
                "recv_time, put_time, suggest_loc, authority, order_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                r + ("常规订单入库",),
            )
        conn.commit()
        payload = inbound_overview.overview(conn, dict(admin), days=2, anchor_date=D)
        # 分时金额：同一行收货/上架各自按发生时间分桶；金额=数量×调拨价
        hourly = {h["hour"]: h for h in payload["hourly"]}
        h10 = hourly[10]
        assert h10["receive_lines"] == 1 and abs(h10["receive_qty"] - 5) < 1e-9, h10
        assert abs(h10["receive_amount"] - 5 * 2.5) < 1e-9, h10
        assert h10["putaway_lines"] == 2 and abs(h10["putaway_qty"] - 5) < 1e-9, h10
        assert abs(h10["putaway_amount"] - 5 * 2.5) < 1e-9, h10
        assert abs(hourly[9]["receive_amount"] - (2 + 8) * 2.5) < 1e-9, hourly[9]
        assert abs(hourly[11]["receive_amount"] - (9 + 6) * 2.5) < 1e-9, hourly[11]
        # 已收货未上架：规范入库行（legacy + dm，同业务键 dm 优先），启用且可见仓，
        # 排除已全部上架与停用仓。
        pending = payload["pending"]
        assert pending["authority"] == "dm" and pending["anchor_date"] == D
        # 基础行 R1(4)/R2(4)/WH3-R1(10) + 本用例行 PR4(3)/PR6(4)/PL1(9)/PR8(2)/PR9(5)
        assert pending["lines"] == 8, pending
        assert abs(pending["qty"] - (4 + 4 + 10 + 3 + 4 + 9 + 2 + 5)) < 1e-9, pending
        assert abs(pending["amount"] - (4 + 4 + 10 + 3 + 4 + 9 + 2 + 5) * 2.5) < 1e-9, pending
        zones = {z["zone_code"] or "__unknown__": z for z in pending["by_zone"]}
        assert zones["F"]["zone_name"] == "散件区" and zones["F"]["lines"] == 2 and abs(zones["F"]["qty"] - 12) < 1e-9, zones
        assert zones["B"]["zone_name"] == "玻璃区" and zones["B"]["lines"] == 1, zones
        assert zones["__unknown__"]["zone_name"] == "未知" and zones["__unknown__"]["lines"] == 5, zones
        assert zones["__unknown__"]["oldest_recv_date"] == "2026-12-27" and zones["__unknown__"]["max_wait_days"] == 2, zones
        by_date = {d["recv_date"]: d for d in pending["by_date"]}
        assert [d["recv_date"] for d in pending["by_date"]] == ["2026-12-27", D], pending["by_date"]
        assert by_date["2026-12-27"]["lines"] == 1 and by_date[D]["lines"] == 7, by_date
        # 普通账号/选中仓只看到所属仓：u1 属于分公司 1，可见 WH1 与 WH2（看不到 WH3 的 10 件）
        u1_payload = inbound_overview.overview(conn, dict(u1), days=2, anchor_date=D)
        assert u1_payload["pending"]["lines"] == 6, u1_payload["pending"]
        assert abs(u1_payload["pending"]["qty"] - (4 + 4 + 3 + 4 + 9 + 2)) < 1e-9, u1_payload["pending"]
        selected = dict(u1)
        selected["selected_warehouse"] = WH2
        sel_payload = inbound_overview.overview(conn, selected, days=2, anchor_date=D)
        assert sel_payload["pending"]["lines"] == 1 and abs(sel_payload["pending"]["qty"] - 2) < 1e-9, sel_payload["pending"]
        # 明细接口：与汇总同口径；库区/未知/日期过滤；分页；已等天数
        detail = inbound_overview.pending_rows(conn, dict(admin), limit=2, offset=0, anchor_date=D)
        assert detail["total"] == 8 and len(detail["rows"]) == 2 and detail["has_more"] is True, detail
        detail2 = inbound_overview.pending_rows(conn, dict(admin), limit=2, offset=6, anchor_date=D)
        assert detail2["total"] == 8 and len(detail2["rows"]) == 2 and detail2["has_more"] is False, detail2
        f_rows = inbound_overview.pending_rows(conn, dict(admin), zone="F", anchor_date=D)
        assert f_rows["total"] == 2 and {r["recv_no"] for r in f_rows["rows"]} == {"PL1", "PR4"}, f_rows
        f_pr4 = [r for r in f_rows["rows"] if r["recv_no"] == "PR4"][0]
        assert f_pr4["zone_name"] == "散件区" and abs(f_pr4["pending_qty"] - 3) < 1e-9, f_pr4
        assert abs(f_pr4["amount"] - 7.5) < 1e-9, f_pr4
        unk_rows = inbound_overview.pending_rows(conn, dict(admin), zone="__unknown__", anchor_date=D)
        assert unk_rows["total"] == 5 and unk_rows["rows"][0]["recv_no"] == "PR6", unk_rows
        assert unk_rows["rows"][0]["zone_name"] == "未知" and unk_rows["rows"][0]["wait_days"] == 2, unk_rows
        day_rows = inbound_overview.pending_rows(conn, dict(admin), recv_date=D, anchor_date=D)
        assert day_rows["total"] == 7 and all(r["recv_date"] == D for r in day_rows["rows"]), day_rows
        u2_rows = inbound_overview.pending_rows(conn, dict(u2), anchor_date=D)
        assert u2_rows["total"] == 0 and u2_rows["rows"] == [], u2_rows
        # 参数校验
        for bad_kw in ({"anchor_date": "2026/12/29"}, {"anchor_date": D, "recv_date": "bad"}):
            try:
                inbound_overview.pending_rows(conn, dict(admin), **bad_kw)
                raise AssertionError("invalid date should raise ValueError")
            except ValueError:
                pass
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [
        test_admin_overview_latest_revision_and_live,
        test_branch_scope_and_selected_warehouse,
        test_people_latest_revision_per_warehouse,
        test_read_uses_settle_state_current_revision_and_status,
        test_validation_and_permissions_registered,
        test_hourly_and_month_to_date_live_scope,
        test_hourly_amount_and_pending_putaway_snapshot,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
