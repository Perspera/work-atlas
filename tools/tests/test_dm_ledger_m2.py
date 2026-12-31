# -*- coding: utf-8 -*-
"""M2 自动化回归：仓库维度、统一账本终态、事实键、旧数据迁移、接管/冻结。"""
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db, warehouses  # noqa: E402
from backend import dm_ledger as dm  # noqa: E402
from backend.collect import ingest  # noqa: E402

FAILS = []
QUERY_DIR = os.path.join(BASE, "tools", "dm_sync", "queries")


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def manifest(code):
    with open(os.path.join(QUERY_DIR, code, "manifest.json"), "r", encoding="utf-8") as fh:
        return json.load(fh)


SHIP_MANIFEST = manifest("ship_tracking")
INBOUND_MANIFEST = manifest("receipt_putaway")


def ship_row(**kw):
    row = {c: None for c in SHIP_MANIFEST["columns"]}
    row.update({
        "订单日期": "2026-12-20", "外部单号": "EXT-1", "外部行号": "1",
        "客户编码": "CUST1", "是否免运费": "免", "客户类型": "4S",
        "wms单号": "WMS123", "订单组号": "GRP1", "区": "A", "wms单行号": "0001",
        "交货地": "重庆", "状态": "待运", "订单生成日期": "2026-12-19",
        "备件编码": "P1", "备件名称": "件1", "订单类型": "常规订单出库",
        "订单数量": "3", "波次号": "W1", "波次号生成时间": "2026-12-20 09:00:00",
        "拣货数量": "0", "出库数量": "0", "是否bo": "否", "发运方式": "公路",
        "金额": "100.50", "出库仓库编码": "WH01", "出库仓库名称": "广州备件主库库",
        "是否需要回传erp": "是", "是否托管库例外": "否", "是否调整": "否",
        "回传erp状态": "未回传ERP", "组波人": "王五",
    })
    row.update(kw)
    return row


def inbound_row(**kw):
    row = {c: None for c in INBOUND_MANIFEST["columns"]}
    row.update({
        "备件编码": "P1", "备件名称": "件1", "收货单号": "R1", "erp仓库名称": "广州备件主库库",
        "订单类型": "常规订单入库", "批次号": "B1", "收货人": "张三", "lpn": "L1",
        "收货量": "2", "收货日期按天": "2026-12-20", "收货日期按月": "2026-12",
        "收货日期": "2026-12-20 09:00:00", "上架量": "0", "推荐库位": "A1",
        "pms单号": "PMS1", "发出单位": "重庆长安", "erp回传状态": "新建",
    })
    row.update(kw)
    return row


def legacy_ship_insert(conn, wms_no, line_no, **fields):
    data = {"wms_no": wms_no, "line_no": line_no, "order_date": "2026-12-20", "status": "待运",
            "erp_required": "是", "erp_status": "未回传ERP", "amount": 1.0, "qty": 1.0}
    data.update(fields)
    cols = list(data.keys())
    conn.execute("INSERT INTO ship_lines(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
                 [data[c] for c in cols])


def legacy_inbound_insert(conn, **fields):
    data = {"recv_no": "R-I", "batch_no": "B-I", "part_code": "P-I", "erp_wh": "广州备件主库库",
            "qty_recv": 2.0, "qty_put": 0.0, "recv_time": "2026-12-20 09:00:00",
            "recv_date": "2026-12-20", "erp_status": "新建", "lpn": "L-I", "recv_person": "甲"}
    data.update(fields)
    if not data.get("line_key"):
        data["line_key"] = "lk-" + str(data.get("recv_no")) + "-" + str(data.get("part_code"))
    cols = list(data.keys())
    conn.execute("INSERT INTO inbound_lines(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
                 [data[c] for c in cols])
    return data["line_key"]


def make_db(tmp, name="dashboard.db"):
    db.DB_PATH = os.path.join(tmp, name)
    db.DATA_DIR = tmp
    db._local = type("L", (), {})()
    return db.init_db()


def main():
    tmp = tempfile.mkdtemp(prefix="dm_ledger_m2_")
    old_path, old_data, old_local = db.DB_PATH, db.DATA_DIR, db._local
    try:
        conn = make_db(tmp)

        # ---------------- 仓库种子 / 分公司 ----------------
        whs = warehouses.list_warehouses(conn)
        check("种子 16 仓", len(whs) == 16, len(whs))
        check("种子 code 连续且缺 5", [w["code"] for w in whs] == ["WMWHSE%d" % n for n in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17)],
              [w["code"] for w in whs])
        w1 = warehouses.get_warehouse(conn, "WMWHSE1")
        w2 = warehouses.get_warehouse(conn, "WMWHSE2")
        check("广州默认 10/10", w1["default_window_days"] == {"ship_tracking": 10, "receipt_putaway": 10}, w1)
        check("其他仓默认 2/5", w2["default_window_days"] == {"ship_tracking": 2, "receipt_putaway": 5}, w2)
        check("初始不预设分公司", all(w["branch_id"] is None for w in whs))
        check("seed flag 已写", db.get_meta(conn, "wh_seed_v1") == "1")
        conn.execute("INSERT INTO wh_branch(name,code,created_at,updated_at) VALUES('广州分公司','GZ','2026-12-24 00:00:00','2026-12-24 00:00:00')")
        bid = conn.execute("SELECT id FROM wh_branch WHERE name='广州分公司'").fetchone()["id"]
        conn.execute("INSERT INTO users(username,pwd_hash,salt,status,created_at) VALUES('u_m2','x','y','active','2026-12-24 00:00:00')")
        uid = conn.execute("SELECT id FROM users WHERE username='u_m2'").fetchone()["id"]
        warehouses.set_user_branch(conn, uid, bid)
        check("设置用户所属分公司", warehouses.get_user_branch_id(conn, uid) == bid)
        check("分公司不存在时报错", _raises(lambda: warehouses.set_user_branch(conn, uid, 9999)))
        conn.execute("UPDATE wh_warehouse SET branch_id=? WHERE code='WMWHSE2'", (bid,))
        conn.execute("UPDATE wh_warehouse SET branch_id=? WHERE code='WMWHSE3'", (bid,))
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE3'")
        check("分公司仅返回启用仓", warehouses.effective_warehouse_codes(conn, {"id": uid}) == ["WMWHSE2"])
        clause, params = warehouses.scope_clause(conn, {"id": uid})
        check("统一范围入口：本分公司只限启用仓",
              clause == " AND warehouse_code IN (?)" and params == ["WMWHSE2"], (clause, params))
        aliased, aliased_params = warehouses.scope_clause(
            conn, {"id": uid}, column="warehouse_code", alias="s"
        )
        check("统一范围入口：表别名生效",
              aliased == " AND s.warehouse_code IN (?)" and aliased_params == ["WMWHSE2"],
              (aliased, aliased_params))

        # 总部/管理员：不限制仓库（仍可在调用方叠加其他过滤）。
        conn.execute("INSERT INTO users(username,pwd_hash,salt,status,created_at) VALUES('u_hq','x','y','active','2026-12-24 00:00:00')")
        hq_id = conn.execute("SELECT id FROM users WHERE username='u_hq'").fetchone()["id"]
        conn.execute("INSERT INTO user_permissions(user_id,perm_code,effect) VALUES(?, 'action.users.manage','allow')", (hq_id,))
        enabled_codes = warehouses.enabled_warehouse_codes(conn)
        check("总部看全部启用仓", warehouses.effective_warehouse_codes(conn, {"id": hq_id}) == enabled_codes)
        check("总部范围入口不加限制", warehouses.scope_clause(conn, {"id": hq_id}) == ("", []))

        # 未分配分公司的普通账号：看不到任何仓库。
        conn.execute("INSERT INTO users(username,pwd_hash,salt,status,created_at) VALUES('u_none','x','y','active','2026-12-24 00:00:00')")
        none_id = conn.execute("SELECT id FROM users WHERE username='u_none'").fetchone()["id"]
        check("未分配分公司账号无可见仓", warehouses.effective_warehouse_codes(conn, {"id": none_id}) == [])
        check("未分配分公司范围入口默认拒绝", warehouses.scope_clause(conn, {"id": none_id}) == (" AND 1=0", []))

        # 越权导出：调用方传了其他分公司的 warehouse_code 参数，也不能越过统一范围。
        def _demo(extra_param):
            sql = (
                "WITH demo(warehouse_code) AS (VALUES('WMWHSE2'),('WMWHSE4')) "
                "SELECT warehouse_code FROM demo WHERE 1=1" + clause + " AND warehouse_code=?"
            )
            return conn.execute(sql, list(params) + [extra_param]).fetchall()
        check("本分公司仓可查", [r["warehouse_code"] for r in _demo("WMWHSE2")] == ["WMWHSE2"])
        check("越权导出传他仓参数返回空", _demo("WMWHSE4") == [])
        check("范围入口拒绝非法列名",
              _raises(lambda: warehouses.scope_clause(conn, {"id": uid}, column="warehouse_code; DROP TABLE users")))
        check("user_scope 返回总部/分公司描述",
              warehouses.user_scope(conn, {"id": uid})["warehouse_codes"] == ["WMWHSE2"]
              and warehouses.user_scope(conn, {"id": uid})["is_hq"] is False
              and warehouses.user_scope(conn, {"id": hq_id})["is_hq"] is True)

        # ---------------- 新表结构 / 触发器 ----------------
        ship_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ship_lines)")}
        inb_cols = {r["name"] for r in conn.execute("PRAGMA table_info(inbound_lines)")}
        check("发运新列齐全", {"warehouse_code", "source", "authority", "fact_key", "biz_date", "external_no",
                          "external_no2", "external_line_no", "customer_code", "customer_type", "order_created_date",
                          "is_bo", "out_warehouse_code", "custody_exempt", "is_adjust"} <= ship_cols)
        check("收货新列齐全", {"warehouse_code", "source", "authority", "fact_key", "biz_date", "recv_month",
                          "suggest_loc", "supplier", "erp_resp", "erp_dt", "ship_no", "invoice_no"} <= inb_cols)
        inb_indexes = {r["name"]: r["unique"] for r in conn.execute("PRAGMA index_list(inbound_lines)")}
        check("旧全局 line_key 唯一索引已移除", not any(name.startswith("sqlite_autoindex") for name in inb_indexes), inb_indexes)
        check("(仓,line_key) 唯一索引存在", inb_indexes.get("ux_inbound_line") == 1 and inb_indexes.get("ux_inbound_fact") == 1, inb_indexes)
        check("发运旧唯一索引已删", not conn.execute("SELECT 1 FROM sqlite_master WHERE name='ux_ship_line'").fetchone())
        check("用户表有 branch_id", "branch_id" in {r["name"] for r in conn.execute("PRAGMA table_info(users)")})

        # ---------------- 终态规则 ----------------
        base_ship = {"status": "已全部发运", "erp_required": "是", "erp_status": "回传ERP成功"}
        check("发运：作业完成+ERP成功→终态", dm.is_ship_terminal(base_ship))
        check("发运：关闭+ERP成功→终态", dm.is_ship_terminal(dict(base_ship, status="关闭")))
        check("发运：已分配不算作业完成", not dm.is_ship_terminal(dict(base_ship, status="已分配")))
        check("发运：ERP失败不终态", not dm.is_ship_terminal(dict(base_ship, erp_status="回传ERP失败")))
        check("发运：明确无需回传→终态", dm.is_ship_terminal({"status": "已全部发运", "erp_required": "否", "erp_status": None}))
        check("发运：需要回传但缺失→不终态", not dm.is_ship_terminal({"status": "已全部发运", "erp_required": "是", "erp_status": None}))
        check("发运：需回传为空→不终态", not dm.is_ship_terminal({"status": "已全部发运", "erp_required": None, "erp_status": "回传ERP成功"}))
        base_in = {"erp_status": "全部成功", "erp_wh": "广州备件主库库", "qty_recv": "2", "qty_put": "2", "put_time": "2026-12-20 10:00:00"}
        check("收货：上架达标+时间+ERP成功→终态", dm.is_inbound_terminal(base_in))
        check("收货：部分上架不终态", not dm.is_inbound_terminal(dict(base_in, qty_put="1")))
        check("收货：上架达标但无时间不终态", not dm.is_inbound_terminal(dict(base_in, put_time=None)))
        check("收货：部分回传不终态", not dm.is_inbound_terminal(dict(base_in, erp_status="部分回传")))
        check("收货：ERP为空不终态", not dm.is_inbound_terminal(dict(base_in, erp_status=None)))
        check("收货：直发库无需上架豁免", dm.is_inbound_terminal({"erp_status": "全部成功", "erp_wh": "长安备件直发库", "qty_recv": "2", "qty_put": "0", "put_time": None}))
        check("收货：托管库无需上架豁免", dm.is_inbound_terminal({"erp_status": "全部成功", "erp_wh": "南宁托管库", "qty_recv": "2", "qty_put": "0", "put_time": None}))
        check("收货：直发库ERP未成功也不终态", not dm.is_inbound_terminal({"erp_status": "新建", "erp_wh": "长安备件直发库", "qty_recv": "2", "qty_put": "0", "put_time": None}))

        # ---------------- 事实键与归一映射 ----------------
        row = ship_row()
        expect = "dm:" + hashlib.sha256(json.dumps(["WMWHSE1", "WMS123", "0001"], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        check("DM 发运事实键独立可复算", dm.dm_fact_key("WMWHSE1", SHIP_MANIFEST, row) == expect)
        check("DM 事实键按仓隔离", dm.dm_fact_key("WMWHSE2", SHIP_MANIFEST, row) != expect)
        check("旧发运事实键规则", dm.legacy_ship_fact_key("WMS123", "0001") == "legacy:ship:%s:%s" % ("WMS123".encode().hex().upper(), "0001".encode().hex().upper()))
        check("旧发运缺键退化 id", dm.legacy_ship_fact_key(None, None, 7) == "legacy:ship:id:7")
        check("旧收货事实键规则", dm.legacy_inbound_fact_key("abc") == "legacy:inbound:" + "abc".encode().hex().upper())

        mapped = dm.normalized_to_db_row("ship_tracking", row)
        check("发运订单日期保持纯日期", mapped["order_date"] == "2026-12-20", mapped["order_date"])
        check("发运订单生成日期保持纯日期", mapped["order_created_date"] == "2026-12-19", mapped["order_created_date"])
        check("发运时间保持 datetime", mapped["wave_time"] == "2026-12-20 09:00:00")
        check("数量转数值", mapped["qty"] == 3.0 and mapped["amount"] == 100.5, (mapped["qty"], mapped["amount"]))
        check("发运 biz_date=订单日期", mapped["biz_date"] == "2026-12-20")
        check("10 个新增发运字段有值", mapped["external_no"] == "EXT-1" and mapped["is_bo"] == "否" and mapped["customer_code"] == "CUST1")

        in_row = inbound_row()
        in_mapped = dm.normalized_to_db_row("receipt_putaway", in_row)
        check("收货日期按天", in_mapped["recv_date"] == "2026-12-20", in_mapped["recv_date"])
        check("收货月归档", in_mapped["recv_month"] == "2026-12" and in_mapped["biz_date"] == "2026-12-20")
        check("收货新增字段落列", in_mapped["suggest_loc"] == "A1" and in_mapped["supplier"] == "重庆长安")
        check("收货数量转数值", in_mapped["qty_recv"] == 2.0 and in_mapped["qty_put"] == 0.0)
        zone_row = inbound_row(**{"外部单号": "EXT-9", "库区编码": "F", "库区": "散件区"})
        zone_map = dm.normalized_to_db_row("receipt_putaway", zone_row)
        check("收货外部单号与权威库区落列",
              zone_map["ext_no"] == "EXT-9" and zone_map["zone_code"] == "F" and zone_map["zone_name"] == "散件区")
        other_map = dm.normalized_to_db_row("receipt_putaway", inbound_row(
            **{"外部单号": "EXT-10", "库区编码": "GK001", "库区": "Other"}))
        check("OTHER 库区归一为空", other_map["zone_code"] is None and other_map["zone_name"] is None)
        unk_loc_map = dm.normalized_to_db_row("receipt_putaway", inbound_row(
            **{"外部单号": "EXT-11", "库区编码": "F", "库区": "散件区", "推荐库位": "UNKNOWN"}))
        check("推荐库位 UNKNOWN 时库区归一为空", unk_loc_map["zone_code"] is None and unk_loc_map["zone_name"] is None)
        date_only_row = inbound_row(**{"收货日期": None, "收货日期按天": "2026-12-14", "上架时间": "2026-12-15 10:00:00"})
        dm_date_only = dm.normalized_to_db_row("receipt_putaway", date_only_row)
        check("收货只给按天时回退纯日期", dm_date_only["recv_time"] == "2026-12-14", dm_date_only["recv_time"])
        check("LPN 展示原值保留", dm.normalized_to_db_row("receipt_putaway", inbound_row(lpn=" "))["lpn"] == " ")
        check("上架日期从时间派生", dm.normalized_to_db_row("receipt_putaway", inbound_row(**{"上架时间": "2026-12-21 08:00:00", "上架日期": None}))["put_date"] == "2026-12-21")

        lk_full = dm.legacy_inbound_line_key(in_row)
        old_full = ingest._inbound_line_key({
            "recv_no": "R1", "batch_no": "B1", "part_code": "P1", "lpn": "L1",
            "erp_wh": "广州备件主库库", "recv_time": "2026-12-20 09:00:00", "qty_recv": 2.0,
        })
        check("旧收货 line_key 与旧 ingest 完全一致（完整时间）", lk_full == old_full)
        lk_fallback = dm.legacy_inbound_line_key(date_only_row)
        old_fallback = ingest._inbound_line_key({
            "recv_no": "R1", "batch_no": "B1", "part_code": "P1", "lpn": "L1",
            "erp_wh": "广州备件主库库", "recv_time": "2026-12-14", "qty_recv": 2.0,
        })
        check("旧收货 line_key 回退日期口径一致", lk_fallback == old_fallback)

        # ---------------- 旧文件导入兼容 ----------------
        old_ship = dm.normalized_to_db_row("ship_tracking", ship_row(**{"wms单号": "WMS-IMPORT", "wms单行号": "0001"}))
        ingest._upsert_ship(conn, [old_ship], 11)
        r = conn.execute("SELECT * FROM ship_lines WHERE wms_no='WMS-IMPORT'").fetchone()
        check("旧发运文件导入仍走 legacy", r["authority"] == "legacy" and r["source"] == "wms_file" and r["warehouse_code"] == "WMWHSE1")
        check("旧发运导入 fact_key 自动回填", r["fact_key"] == dm.legacy_ship_fact_key("WMS-IMPORT", "0001"), r["fact_key"])
        old_ship2 = dm.normalized_to_db_row("ship_tracking", ship_row(**{"wms单号": "WMS-IMPORT", "wms单行号": "0001", "状态": "已发放"}))
        ingest._upsert_ship(conn, [old_ship2], 12)
        check("旧发运重复导入更新不增行", conn.execute("SELECT COUNT(*) c FROM ship_lines WHERE wms_no='WMS-IMPORT'").fetchone()["c"] == 1
              and conn.execute("SELECT status FROM ship_lines WHERE wms_no='WMS-IMPORT'").fetchone()["status"] == "已发放")

        old_in = dm.normalized_to_db_row("receipt_putaway", in_row)
        old_in["line_key"] = lk_full
        ingest._upsert_inbound(conn, [old_in], 21)
        r_in = conn.execute("SELECT * FROM inbound_lines WHERE line_key=?", (lk_full,)).fetchone()
        check("旧收货文件导入仍走 legacy", r_in["authority"] == "legacy" and r_in["warehouse_code"] == "WMWHSE1" and r_in["fact_key"] == dm.legacy_inbound_fact_key(lk_full))

        # ---------------- 发运逐行接管 / 冻结 ----------------
        legacy_ship_insert(conn, "WMS123", "0001", status="待运", erp_required="是", erp_status="未回传ERP", amount=1.0, qty=1.0)
        old_open_id = conn.execute("SELECT id FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='WMS123' AND line_no='0001'").fetchone()["id"]
        q = dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [ship_row()], SHIP_MANIFEST)
        check("旧发运未完成行被接管", q["taken_over"] == 1 and q["inserted"] == 0, q)
        r = conn.execute("SELECT * FROM ship_lines WHERE wms_no='WMS123'").fetchone()
        check("接管后 authority=dm/source=dm", r["authority"] == "dm" and r["source"] == "dm" and r["warehouse_code"] == "WMWHSE1")
        check("接管保留原 id 并升级为 DM 键", r["id"] == old_open_id and r["fact_key"] == dm.dm_fact_key("WMWHSE1", SHIP_MANIFEST, ship_row()))
        dm_row = r["id"]
        q = dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [ship_row(**{"优先级": "x"} if False else {"状态": "已全部发运", "回传erp状态": "回传ERP成功", "金额": "200.00"})], SHIP_MANIFEST)
        check("DM 未终态行继续更新", q["updated"] == 1, q)
        r = conn.execute("SELECT * FROM ship_lines WHERE id=?", (dm_row,)).fetchone()
        check("DM 更新落列正确", r["status"] == "已全部发运" and r["erp_status"] == "回传ERP成功" and abs(r["amount"] - 200.0) < 1e-9)
        old_import = dm.normalized_to_db_row("ship_tracking", ship_row(**{"wms单号": "WMS123", "wms单行号": "0001", "状态": "待运"}))
        ingest._upsert_ship(conn, [old_import], 13)
        r = conn.execute("SELECT * FROM ship_lines WHERE id=?", (dm_row,)).fetchone()
        check("旧下载文件不得覆盖 DM 已接管行", r["status"] == "已全部发运" and r["amount"] == 200.0)
        q = dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [ship_row(**{"状态": "已全部发运", "回传erp状态": "回传ERP成功", "金额": "999.00"})], SHIP_MANIFEST)
        r = conn.execute("SELECT * FROM ship_lines WHERE id=?", (dm_row,)).fetchone()
        check("DM 已终态行冻结", q["frozen_dm"] == 1 and q["updated"] == 0 and abs(r["amount"] - 200.0) < 1e-9, q)

        legacy_ship_insert(conn, "WMS-OLD-DONE", "0001", status="已全部发运", erp_required="是", erp_status="回传ERP成功", amount=55.0)
        old_done = conn.execute("SELECT * FROM ship_lines WHERE wms_no='WMS-OLD-DONE'").fetchone()
        q = dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [ship_row(**{"wms单号": "WMS-OLD-DONE", "wms单行号": "0001", "状态": "已全部发运", "回传erp状态": "回传ERP成功", "金额": "888.00"})], SHIP_MANIFEST)
        r = conn.execute("SELECT * FROM ship_lines WHERE id=?", (old_done["id"],)).fetchone()
        check("旧发运已完成行冻结", q["frozen_legacy"] == 1 and abs(r["amount"] - 55.0) < 1e-9 and r["authority"] == "legacy" and r["fact_key"] == old_done["fact_key"], q)

        conflict_in = ship_row(**{"wms单号": "WMS-CONFLICT", "wms单行号": "0001"})
        # 制造账本不应出现的异常态：同一业务键同时有一条 legacy 行和一条 authority=dm 的行。
        legacy_ship_insert(conn, "WMS-CONFLICT", "0001", status="待运", erp_required="是", erp_status="未回传ERP")
        conn.execute(
            "INSERT INTO ship_lines(wms_no,line_no,status,erp_required,erp_status,order_date,source,authority,fact_key,warehouse_code) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("WMS-CONFLICT", "0001", "待运", "是", "未回传ERP", "2026-12-20", "dm", "dm",
             dm.dm_fact_key("WMWHSE1", SHIP_MANIFEST, conflict_in), "WMWHSE1"),
        )
        # 两条同业务键：legacy 行与 dm 行。dry_run 报告冲突，非 dry_run 拒绝。
        qdry = dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [conflict_in], SHIP_MANIFEST, dry_run=True)
        check("DM/旧行同键冲突→dry_run 报告不写", len(qdry["conflicts"]) == 1, qdry)
        check("DM/旧行同键冲突→非 dry_run 拒绝", _raises(lambda: dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [conflict_in], SHIP_MANIFEST)))
        before = conn.execute("SELECT COUNT(*) c FROM ship_lines WHERE wms_no='WMS-CONFLICT'").fetchone()["c"]
        check("批次内重复 DM 键被拒绝", _raises(lambda: dm.apply_dm_rows(conn, "WMWHSE1", "ship_tracking", [ship_row(), ship_row()], SHIP_MANIFEST)))
        check("重复键失败不增行", conn.execute("SELECT COUNT(*) c FROM ship_lines WHERE wms_no='WMS123'").fetchone()["c"] == 1)

        # ---------------- 新仓隔离：相同 WMS 号/行号在 WMWHSE2 另建 DM 行 ----------------
        q = dm.apply_dm_rows(conn, "WMWHSE2", "ship_tracking", [ship_row(**{"订单数量": "9"})], SHIP_MANIFEST)
        check("同键数据在另一仓独立插入", q["inserted"] == 1 and q["taken_over"] == 0, q)
        check("WMWHSE1 行未被 WMWHSE2 同步触碰", conn.execute("SELECT qty FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='WMS123'").fetchone()["qty"] == 3.0)
        check("DM 事实键按仓唯一", conn.execute("SELECT COUNT(*) c FROM ship_lines WHERE wms_no='WMS123' AND warehouse_code IN ('WMWHSE1','WMWHSE2')").fetchone()["c"] == 2)

        # ---------------- 收货逐行接管 / 豁免冻结 / 仓隔离 ----------------
        in_new = inbound_row(**{"收货单号": "R-DM", "备件编码": "P-DM", "lpn": "L-DM", "收货日期": "2026-12-20 09:00:00"})
        q = dm.apply_dm_rows(conn, "WMWHSE1", "receipt_putaway", [in_new], INBOUND_MANIFEST)
        check("新收货 DM 行插入", q["inserted"] == 1, q)
        got = conn.execute("SELECT * FROM inbound_lines WHERE recv_no='R-DM' AND warehouse_code='WMWHSE1'").fetchone()
        check("收货新增列 + 事实键写库", got["authority"] == "dm" and got["suggest_loc"] == "A1" and got["supplier"] == "重庆长安" and got["fact_key"] == dm.dm_fact_key("WMWHSE1", INBOUND_MANIFEST, in_new))

        # 旧收货未完成行：先旧文件导入，再 DM 接管
        take_row = inbound_row(**{"收货单号": "R-TAKE", "备件编码": "P-TAKE", "lpn": "L-TAKE"})
        lk_take = dm.legacy_inbound_line_key(take_row)
        old_take = dm.normalized_to_db_row("receipt_putaway", take_row); old_take["line_key"] = lk_take
        ingest._upsert_inbound(conn, [old_take], 31)
        old_id = conn.execute("SELECT id FROM inbound_lines WHERE line_key=? AND warehouse_code='WMWHSE1'", (lk_take,)).fetchone()["id"]
        take_dm = inbound_row(**{"收货单号": "R-TAKE", "备件编码": "P-TAKE", "lpn": "L-TAKE", "收货量": "2", "上架量": "2",
                                 "上架时间": "2026-12-20 10:00:00", "上架日期": "2026-12-20", "erp回传状态": "全部成功"})
        q = dm.apply_dm_rows(conn, "WMWHSE1", "receipt_putaway", [take_dm], INBOUND_MANIFEST)
        got = conn.execute("SELECT * FROM inbound_lines WHERE id=?", (old_id,)).fetchone()
        check("旧收货未完成行按旧 line_key 接管并复用 id", q["taken_over"] == 1 and got["authority"] == "dm" and got["line_key"] == lk_take, q)
        check("接管写 DM 键并保留新列", got["fact_key"] == dm.dm_fact_key("WMWHSE1", INBOUND_MANIFEST, take_dm) and got["erp_status"] == "全部成功")
        old_take2 = dm.normalized_to_db_row("receipt_putaway", inbound_row(**{"收货单号": "R-TAKE", "备件编码": "P-TAKE", "lpn": "L-TAKE"})); old_take2["line_key"] = lk_take
        ingest._upsert_inbound(conn, [old_take2], 32)
        got = conn.execute("SELECT * FROM inbound_lines WHERE id=?", (old_id,)).fetchone()
        check("旧下载文件不得覆盖 DM 收货行", got["erp_status"] == "全部成功" and got["qty_put"] == 2.0)
        q = dm.apply_dm_rows(conn, "WMWHSE1", "receipt_putaway", [dict(take_dm, **{"上架库位": "CHANGED"})], INBOUND_MANIFEST)
        got = conn.execute("SELECT * FROM inbound_lines WHERE id=?", (old_id,)).fetchone()
        check("DM 已终态收货行冻结", q["frozen_dm"] == 1 and got["put_location"] is None, q)

        # 旧直发库（豁免）终态冻结
        direct_row = inbound_row(**{"收货单号": "R-DIRECT", "备件编码": "P-DIRECT", "lpn": "L-DIRECT", "erp仓库名称": "长安备件直发库",
                                    "上架量": "0", "上架时间": None, "上架日期": None, "erp回传状态": "全部成功"})
        lk_direct = dm.legacy_inbound_line_key(direct_row)
        old_direct = dm.normalized_to_db_row("receipt_putaway", direct_row); old_direct["line_key"] = lk_direct
        ingest._upsert_inbound(conn, [old_direct], 33)
        direct_id = conn.execute("SELECT id FROM inbound_lines WHERE line_key=?", (lk_direct,)).fetchone()["id"]
        q = dm.apply_dm_rows(conn, "WMWHSE1", "receipt_putaway", [dict(direct_row, **{"推荐库位": "CHANGED"})], INBOUND_MANIFEST)
        got = conn.execute("SELECT * FROM inbound_lines WHERE id=?", (direct_id,)).fetchone()
        check("直发库旧终态行冻结不更新", q["frozen_legacy"] == 1 and got["suggest_loc"] is None, q)

        # 仓隔离：同一收货业务数据在 WMWHSE2 独立插入，不改 WMWHSE1 旧行
        iso = inbound_row(**{"收货单号": "R-ISO", "备件编码": "P-ISO", "lpn": "L-ISO"})
        lk_iso = dm.legacy_inbound_line_key(iso)
        old_iso = dm.normalized_to_db_row("receipt_putaway", iso); old_iso["line_key"] = lk_iso
        ingest._upsert_inbound(conn, [old_iso], 34)
        q = dm.apply_dm_rows(conn, "WMWHSE2", "receipt_putaway", [iso], INBOUND_MANIFEST)
        check("同一 line_key 可跨仓存在", q["inserted"] == 1 and q["taken_over"] == 0, q)
        check("跨仓插入不改 WMWHSE1 legcay 行", conn.execute("SELECT authority FROM inbound_lines WHERE line_key=? AND warehouse_code='WMWHSE1'", (lk_iso,)).fetchone()["authority"] == "legacy")
        check("跨仓同 line_key 两行并存", conn.execute("SELECT COUNT(*) c FROM inbound_lines WHERE line_key=?", (lk_iso,)).fetchone()["c"] == 2)

        # ---------------- 对账汇总 ----------------
        rep = dm.reconciliation_report(conn, "WMWHSE1", "ship_tracking")
        check("对账返回统计结构", rep["ship_tracking"]["total"] > 0 and rep["ship_tracking"]["terminal"] >= 1 and "by_authority" in rep["ship_tracking"])
        rep2 = dm.reconciliation_report(conn, "WMWHSE1", "receipt_putaway")
        check("收货对账 open/terminal 划分", rep2["receipt_putaway"]["terminal"] >= 1 and rep2["receipt_putaway"]["open"] >= 1)

        # ---------------- 幂等 init ----------------
        count_ship = conn.execute("SELECT COUNT(*) c FROM ship_lines").fetchone()["c"]
        count_in = conn.execute("SELECT COUNT(*) c FROM inbound_lines").fetchone()["c"]
        conn2 = db.init_db()
        check("二次 init 不增数据", conn2.execute("SELECT COUNT(*) c FROM ship_lines").fetchone()["c"] == count_ship
              and conn2.execute("SELECT COUNT(*) c FROM inbound_lines").fetchone()["c"] == count_in)
        check("二次 init 保留管理员改过的仓名/归属", warehouses.get_warehouse(conn2, "WMWHSE2")["branch_id"] == bid)
        conn = conn2

        # ---------------- 旧库迁移：inbound UNIQUE 列重建 ----------------
        legacy_dir = os.path.join(tmp, "legacy")
        os.makedirs(legacy_dir, exist_ok=True)
        lp = os.path.join(legacy_dir, "dashboard.db")
        raw = sqlite3.connect(lp)
        raw.executescript("""
        CREATE TABLE inbound_lines (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          src_file_id INTEGER DEFAULT 0,
          recv_no TEXT, batch_no TEXT, part_code TEXT, part_name TEXT, lpn TEXT,
          erp_wh TEXT, order_type TEXT,
          qty_recv REAL DEFAULT 0, qty_put REAL DEFAULT 0,
          recv_person TEXT, recv_time TEXT, recv_date TEXT,
          put_person TEXT, put_time TEXT, put_date TEXT, put_location TEXT,
          pms_no TEXT, erp_status TEXT,
          line_key TEXT UNIQUE
        );
        INSERT INTO inbound_lines(recv_no,batch_no,part_code,part_name,lpn,erp_wh,order_type,qty_recv,qty_put,recv_person,recv_time,recv_date,put_person,put_time,put_date,put_location,pms_no,erp_status,line_key)
        VALUES('R-OLD','B-OLD','P-OLD','旧件','L-OLD','广州备件主库库','常规订单入库',2,0,'甲','2026-12-01 10:00:00','2026-12-01',NULL,NULL,NULL,NULL,'PMS-OLD','新建','legacy-line-1');
        """)
        raw.commit(); raw.close()
        conn_l = make_db(legacy_dir)
        row_old = conn_l.execute("SELECT * FROM inbound_lines WHERE recv_no='R-OLD'").fetchone()
        check("旧库迁移保留旧行与主键", row_old is not None and row_old["id"] == 1 and row_old["part_name"] == "旧件")
        check("旧库迁移补新列默认值", row_old["warehouse_code"] == "WMWHSE1" and row_old["source"] == "wms_file" and row_old["authority"] == "legacy")
        check("旧库迁移补外部单号与库区列为空", row_old["ext_no"] is None and row_old["zone_code"] is None and row_old["zone_name"] is None)
        check("旧库迁移补 legacy 事实键", row_old["fact_key"] == dm.legacy_inbound_fact_key("legacy-line-1") and row_old["recv_month"] == "2026-12" and row_old["biz_date"] == "2026-12-01")
        idx_l = {r["name"]: r["unique"] for r in conn_l.execute("PRAGMA index_list(inbound_lines)")}
        check("旧库迁移去全局 line_key 唯一", not any(n.startswith("sqlite_autoindex") for n in idx_l) and idx_l.get("ux_inbound_line") == 1, idx_l)
        conn_l.execute("INSERT INTO inbound_lines(recv_no,line_key,warehouse_code,fact_key,source,authority) VALUES('R-OLD-2','legacy-line-1','WMWHSE2','dm:other','dm','dm')")
        check("旧库重建后同 line_key 可跨仓", conn_l.execute("SELECT COUNT(*) c FROM inbound_lines WHERE line_key='legacy-line-1'").fetchone()["c"] == 2)
        check("旧库重建后同仓同 line_key 仍被拒", _raises(lambda: conn_l.execute("INSERT INTO inbound_lines(recv_no,line_key,warehouse_code,fact_key,source,authority) VALUES('R-OLD-3','legacy-line-1','WMWHSE2','dm:other2','dm','dm')")))
        n_rows = conn_l.execute("SELECT COUNT(*) c FROM inbound_lines").fetchone()["c"]
        conn_l = db.init_db()
        check("旧库迁移可重复执行", conn_l.execute("SELECT COUNT(*) c FROM inbound_lines").fetchone()["c"] == n_rows)

    finally:
        db.DB_PATH, db.DATA_DIR, db._local = old_path, old_data, old_local
        shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


def _raises(fn, exc=Exception):
    try:
        fn()
    except exc:
        return True
    return False


if __name__ == "__main__":
    sys.exit(main())
