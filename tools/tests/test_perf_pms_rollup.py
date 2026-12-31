# -*- coding: utf-8 -*-
"""S2 PMS 日汇总：summary 快路径与 v_pms_calc 明细口径逐项对账。"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend.collect import pms_ingest  # noqa: E402
from backend.core import db  # noqa: E402
from backend.domain import metrics, pms_rollup  # noqa: E402


def _line(conn, key, wh, submit, sale_org, dealer, part, mode, qty, sat_qty, days, amount=100.0, **kw):
    conn.execute(
        "INSERT INTO pms_line(line_key, warehouse_code, export_date, submit_date, sale_org, dealer_code, "
        "dealer_name, part_code, part_name, order_no, satisfy_mode, qty, satisfy_qty, amount, "
        "days_to_sale, lc, is_controlled, is_satisfied) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            key, wh, "2026-12-31", submit, sale_org, dealer, "经销商" + dealer, part, "零件" + part,
            "ORD-" + key, mode, qty, sat_qty, amount, days, kw.get("lc", ""),
            kw.get("controlled", ""), kw.get("satisfied", ""),
        ),
    )


def _close(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        assert set(a) == set(b), (path, set(a) ^ set(b))
        for k in a:
            _close(a[k], b[k], path + "." + str(k))
    elif isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b), (path, len(a), len(b))
        for i, (x, y) in enumerate(zip(a, b)):
            _close(x, y, path + "[%d]" % i)
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        assert abs(float(a) - float(b)) < 1e-6, (path, a, b)
    else:
        assert a == b, (path, a, b)


def main():
    work = tempfile.mkdtemp(prefix="wa_pms_rollup_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        conn = db.init_db()
        pms_ingest.ensure_schema(conn)
        metrics.ensure_view(conn)
        D = "2026-12-30"
        conn.execute(
            "INSERT INTO pms_newpart(part_code, part_name, list_month, updated_at) VALUES('P9','新品','2026-12','2026-12-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO pms_dealer_owner(dealer_code, dealer_name, region_group, owner, updated_at) "
            "VALUES('D1','经销商D1','华东','张三','2026-12-01 00:00:00')"
        )
        # 多品牌/多满足方式/新品/关闭/受控/LC/数量不等/未来日期
        _line(conn, "K1", "WMWHSE1", D, "品牌", "D1", "P1", "本地配送中心满足", 2, 2, 1)
        _line(conn, "K2", "WMWHSE1", D, "品牌", "D1", "P1", "中心库库存满足", 3, 3, 5)
        _line(conn, "K3", "WMWHSE1", D, "凯程", "D2", "P2", "本地配送中心满足", 4, 2, 0, amount=50)
        _line(conn, "K4", "WMWHSE1", "2026-12-29", "凯程", "D2", "P9", "本地配送中心在途满足", 1, 1, 1)
        _line(conn, "K5", "WMWHSE1", D, "品牌", "D3", "P3", "本地配送中心满足", 1, 1, 1, satisfied="已关闭")
        _line(conn, "K6", "WMWHSE1", D, "品牌", "D3", "P3", "本地配送中心满足", 1, 1, 1, lc="O")
        _line(conn, "K7", "WMWHSE1", D, "品牌", "D3", "P3", "", 1, 1, None)
        _line(conn, "K8", "WMWHSE2", D, "品牌", "D1", "P1", "本地配送中心满足", 6, 6, 0)
        _line(conn, "K9", "WMWHSE1", "2027-01-02", "品牌", "D1", "P1", "本地配送中心满足", 9, 9, 0)

        fast = metrics.summary(conn, {})
        orig_ensure = pms_rollup.ensure
        pms_rollup.ensure = lambda c: False
        try:
            detail = metrics.summary(conn, {})
        finally:
            pms_rollup.ensure = orig_ensure
        _close(fast, detail)
        assert fast["ready"] and fast["total_lines"] if "total_lines" in fast else True
        assert fast["window_lines"] == 8, fast["window_lines"]

        # 分仓过滤一致
        fast_w2 = metrics.summary(conn, {}, warehouse_codes=["WMWHSE2"])
        pms_rollup.ensure = lambda c: False
        try:
            detail_w2 = metrics.summary(conn, {}, warehouse_codes=["WMWHSE2"])
        finally:
            pms_rollup.ensure = orig_ensure
        _close(fast_w2, detail_w2)

        # 新品清单与负责人映射变化后自动重建
        conn.execute(
            "INSERT INTO pms_newpart(part_code, part_name, list_month, updated_at) VALUES('P1','新品P1','2026-12','2026-12-31 00:00:00')"
        )
        conn.execute("UPDATE pms_dealer_owner SET owner='李四', updated_at='2026-12-31 00:00:00' WHERE dealer_code='D2'")
        fast2 = metrics.summary(conn, {})
        pms_rollup.ensure = lambda c: False
        try:
            detail2 = metrics.summary(conn, {})
        finally:
            pms_rollup.ensure = orig_ensure
        _close(fast2, detail2)
        assert fast2["newpart"]["denom"] != fast["newpart"]["denom"], (fast2["newpart"], fast["newpart"])
        print("test_perf_pms_rollup: passed")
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
