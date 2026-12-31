# -*- coding: utf-8 -*-
"""S2 扩展汇总：入库日/小时汇总与 widgets lines 快路径对账。"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend.core import db, warehouses  # noqa: E402
from backend.domain import inbound_overview, rollup, widgets  # noqa: E402


def _ship(conn, biz_date, wave, group_no, warehouse, **kw):
    cols = {
        "biz_date": biz_date, "order_date": biz_date, "wave_no": wave,
        "wms_no": kw.get("wms_no", "SO-" + group_no), "line_no": kw.get("line_no", "1"),
        "group_no": group_no, "warehouse_code": warehouse,
        "zone": kw.get("zone", "A库区"), "doc_type": kw.get("doc_type", "销售出库"),
        "dealer_full": kw.get("dealer_full", "经销商A"),
        "amount": kw.get("amount", 100.0), "qty": kw.get("qty", 2),
        "pick_time": kw.get("pick_time", ""), "check_time": kw.get("check_time", ""),
        "out_time": kw.get("out_time", ""), "status": kw.get("status", "已出库"),
        "erp_status": kw.get("erp_status", ""),
    }
    conn.execute(
        "INSERT INTO ship_lines(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
        list(cols.values()),
    )


def _inbound(conn, warehouse, recv_no, part, recv_date, **kw):
    cols = {
        "warehouse_code": warehouse, "recv_no": recv_no, "batch_no": kw.get("batch_no", "B1"),
        "part_code": part, "lpn": kw.get("lpn", "L1"), "order_type": kw.get("order_type", "常规订单入库"),
        "authority": kw.get("authority", "dm"), "recv_time": kw.get("recv_time", recv_date + " 09:00:00"),
        "recv_date": recv_date, "qty_recv": kw.get("qty_recv", 10), "qty_put": kw.get("qty_put", 0),
        "put_time": kw.get("put_time", ""), "put_date": kw.get("put_date", ""),
        "supplier": kw.get("supplier", "供应商甲"), "fact_key": kw.get("fact_key", recv_no + ":" + part),
    }
    conn.execute(
        "INSERT INTO inbound_lines(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
        list(cols.values()),
    )


def main():
    work = tempfile.mkdtemp(prefix="wa_rollup_more_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        conn = db.init_db()
        D1, D2 = "2026-12-29", "2026-12-30"
        for wh_code in ("WMWHSE1", "WMWHSE2"):
            conn.execute(
                "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_at) "
                "VALUES(?, 'W1', ?, ?)",
                (D1, wh_code, db.now_str()),
            )
        for wh_code in ("WMWHSE1", "WMWHSE2"):
            conn.execute(
                "INSERT INTO dealer_map(warehouse_code, full_name, short_name, region, route) "
                "VALUES(?, '经销商A', '经销商A', '华南', '顺丰速运')",
                (wh_code,),
            )
            conn.execute(
                "INSERT INTO dealer_map(warehouse_code, full_name, short_name, region, route) "
                "VALUES(?, '经销商B', '经销商B', '华南', '京东物流')",
                (wh_code,),
            )
        db.refresh_dealer_lookup(conn)
        conn.execute("INSERT INTO part_master(sku, part_name, price) VALUES('P1','零件1', 5.0)")
        conn.execute("INSERT INTO part_master(sku, part_name, price) VALUES('P2','零件2', 10.0)")

        # 发运：多维度/多状态/多 ERP 状态
        _ship(conn, D1, "W1", "G1", "WMWHSE1", wms_no="S1", zone="A库区",
              pick_time=D1 + " 09:00:00", check_time=D1 + " 09:10:00",
              out_time=D1 + " 09:20:00", erp_status="回传ERP成功")
        _ship(conn, D1, "W1", "G2", "WMWHSE1", wms_no="S2", zone="B库区",
              pick_time=D1 + " 10:00:00", erp_status="回传ERP失败", dealer_full="经销商B")
        _ship(conn, D1, "W1", "G3", "WMWHSE1", wms_no="S3", zone="A库区",
              erp_status="未回传ERP", dealer_full="经销商B")
        _ship(conn, D1, "W1", "G4", "WMWHSE2", wms_no="S4", zone="A库区", amount=50.0)
        conn.execute(
            "INSERT INTO order_overrides(biz_date, group_no, route_override, include_flag) VALUES(?,?,?,1)",
            (D1, "G3", "自有线路"),
        )

        for dim, metrics, flt in [
            ("route", ["rows", "amount", "picked", "checked", "out", "unchecked", "unpicked",
                       "pending", "checked_rate", "picked_rate", "out_rate",
                       "erp_failed_lines", "erp_failed_amount", "erp_missing_lines", "erp_missing_amount"], {}),
            ("zone", ["rows", "amount"], {}),
            ("doc_type", ["rows", "qty"], {"route": ["顺丰速运"]}),
            ("status", ["rows", "out"], {}),
            ("route", ["rows"], {"zone": ["A库区"]}),
        ]:
            spec = widgets.normalize_spec({"dataset": "lines", "dimension": dim, "metrics": metrics, "filter": flt})
            orig = rollup.ship_line_query
            rollup.ship_line_query = lambda *a, **k: None
            try:
                detail = widgets._run_uncached(conn, D1, None, spec, True)
            finally:
                rollup.ship_line_query = orig
            fast = widgets._run_uncached(conn, D1, None, spec, True)
            assert fast["categories"] == detail["categories"], (dim, fast["categories"], detail["categories"])
            assert fast["series"] == detail["series"], (dim, fast["series"], detail["series"])

        # 单值快路径与明细一致
        for metric, flt in [("rows", {}), ("amount", {}), ("out_rate", {}), ("erp_failed_lines", {})]:
            spec = widgets.normalize_spec({"dataset": "lines", "metrics": [metric], "filter": flt})
            orig = rollup.ship_line_total
            rollup.ship_line_total = lambda *a, **k: None
            try:
                detail = widgets._single_value_uncached(conn, D1, None, spec, True)
            finally:
                rollup.ship_line_total = orig
            fast = widgets._single_value_uncached(conn, D1, None, spec, True)
            assert fast["value"] == detail["value"], (metric, fast, detail)

        # 仓库范围隔离：只看 WMWHSE2 时只统计该仓
        warehouses.install_codes_scope(conn, ["WMWHSE2"], tables=warehouses.READ_SCOPE_TABLES)
        spec = widgets.normalize_spec({"dataset": "lines", "dimension": "zone", "metrics": ["rows", "amount"]})
        scoped = widgets._run_uncached(conn, D1, None, spec, True)
        assert scoped["series"][0]["values"] == [1], scoped
        warehouses.clear_session_scope(conn)

        # 经销商线路变更后刷新 lookup → 汇总标脏并重算
        conn.execute("UPDATE dealer_map SET route='顺丰速运' WHERE short_name='经销商B'")
        db.refresh_dealer_lookup(conn)
        spec = widgets.normalize_spec({"dataset": "lines", "dimension": "route", "metrics": ["rows"]})
        after = widgets._run_uncached(conn, D1, None, spec, True)
        routes = dict(zip(after["categories"], after["series"][0]["values"]))
        assert routes.get("顺丰速运") == 4, routes

        # 入库：dm 覆盖 legacy 重复、白名单外订单类型剔除、上架日期与收货日期分离
        _inbound(conn, "WMWHSE1", "R1", "P1", D1, authority="legacy", qty_recv=10, fact_key="legacy-R1")
        _inbound(conn, "WMWHSE1", "R1", "P1", D1, authority="dm", qty_recv=8,
                 qty_put=8, put_time=D1 + " 11:00:00", put_date=D1, fact_key="dm-R1")
        _inbound(conn, "WMWHSE1", "R2", "P2", D1, authority="dm", qty_recv=3,
                 qty_put=0, fact_key="dm-R2")
        _inbound(conn, "WMWHSE1", "R3", "P1", D1, order_type="零售订单", authority="dm",
                 qty_recv=99, fact_key="dm-R3")
        # D2 收货，D2 上架（同时测试上架日期桶）
        _inbound(conn, "WMWHSE2", "R4", "P2", D2, authority="dm", qty_recv=5,
                 qty_put=5, put_time=D2 + " 15:30:00", put_date=D2, fact_key="dm-R4")

        def compare_inbound(codes, day):
            orig_daily, orig_hourly = rollup.inbound_daily, rollup.inbound_hourly
            rollup.inbound_daily = lambda *a, **k: None
            rollup.inbound_hourly = lambda *a, **k: None
            try:
                d_live = inbound_overview._live_metrics(conn, codes, day)
                d_hour = inbound_overview._hourly(conn, codes, day)
            finally:
                rollup.inbound_daily, rollup.inbound_hourly = orig_daily, orig_hourly
            f_live = inbound_overview._live_metrics(conn, codes, day)
            f_hour = inbound_overview._hourly(conn, codes, day)
            assert f_live == d_live, (codes, day, f_live, d_live)
            assert f_hour == d_hour, (codes, day, f_hour, d_hour)
            return f_live

        live1 = compare_inbound(["WMWHSE1"], D1)
        assert live1[0]["receive_lines"] == 2 and live1[0]["receive_qty"] == 11.0, live1
        assert live1[0]["putaway_lines"] == 1 and live1[0]["putaway_amount"] == 40.0, live1
        compare_inbound(["WMWHSE1", "WMWHSE2"], D1)
        compare_inbound(["WMWHSE2"], D2)

        # 价格变化后汇总需重算（签名变化）
        conn.execute("UPDATE part_master SET price=20.0 WHERE sku='P2'")
        live2 = compare_inbound(["WMWHSE1"], D1)
        assert abs(live2[0]["receive_amount"] - (8 * 5.0 + 3 * 20.0)) < 1e-6, live2

        # 更新行（上架）触发脏日期刷新
        conn.execute(
            "UPDATE inbound_lines SET qty_put=3, put_time=?, put_date=? WHERE recv_no='R2'",
            (D1 + " 12:00:00", D1),
        )
        compare_inbound(["WMWHSE1"], D1)
        print("test_perf_rollup_more: passed")
    finally:
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
