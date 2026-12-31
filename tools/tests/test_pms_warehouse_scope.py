# -*- coding: utf-8 -*-
"""PMS 源表仓库维度与 R5 分仓对账单元测试。

覆盖：
1. 旧库平滑迁移：无 warehouse_code 的 pms_line / pms_metric_daily 幂等补列、回填 WMWHSE1、重建复合主键并升级 v_pms_calc；
2. 上传账号归属：分公司单仓账号自动归属本仓（禁止越权指定他仓）；总部多仓账号未选仓时 400、选仓后正常入库；
3. 按仓分区替换：A 仓与 B 仓上传相同行号/订单号互不冲突、B 仓重传不覆盖 A 仓数据；
4. 查询与缓存隔离：summary / escape / escape_agg / lines / dealers 按仓库隔离返回与缓存；
5. R5 分仓对账：同仓匹配通过、篡改快照拦 finalize、他仓无快照记 not_applicable 且不伪造通过。
"""

import datetime
import io
import os
import shutil
import sqlite3
import sys
import tempfile

import openpyxl

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import metrics_mixin  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from backend.collect import pms_ingest  # noqa: E402
from backend.core import auth, db, warehouses as wh  # noqa: E402
from backend.domain import metrics  # noqa: E402
from backend.settlement import engine  # noqa: E402


def _make_pms_xlsx(rows_data):
    """按 pms_ingest.COL 固定列位生成最小合法的《派单监控表.xlsx》字节流。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    max_col = max(pms_ingest.COL.values()) + 1
    header = [""] * max_col
    for k, idx in pms_ingest.COL.items():
        header[idx] = k
    ws.append(header)
    for item in rows_data:
        row = [""] * max_col
        for k, val in item.items():
            if k in pms_ingest.COL:
                row[pms_ingest.COL[k]] = val
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _sample_row(order_no, dealer_code, part_code, qty=10, satisfy_qty=10,
                satisfy_mode="本地配送中心库存满足", submit_date="2026-12-20",
                sales_time="2026-12-21 10:00:00", sale_org="品牌事业部"):
    return {
        "dealer_code": dealer_code,
        "dealer_name": "经销商-" + dealer_code,
        "region": "区域A",
        "sale_org": sale_org,
        "order_no": order_no,
        "submit_date": submit_date,
        "order_type": "正常",
        "part_code": part_code,
        "part_name": "件-" + part_code,
        "qty": qty,
        "amount": 100.0,
        "buyer": "buyer",
        "is_satisfied": "是",
        "satisfy_mode": satisfy_mode,
        "satisfy_time": sales_time,
        "satisfy_qty": satisfy_qty,
        "bo_qty": 0,
        "bo_time": "",
        "close_qty": 0,
        "close_time": "",
        "sales_time": sales_time,
        "lc": "",
        "is_controlled": "否",
    }


class DummyHandler(metrics_mixin.MetricsMixin):
    def __init__(self, conn, user):
        self.conn = conn
        self.user = user
        self.last_out = None
        self._raw = b""
        self._body = {}

    def require(self, *_args, **_kwargs):
        return None

    def json_out(self, payload, *_args, **_kwargs):
        self.last_out = payload
        return payload

    def client_ip(self):
        return "127.0.0.1"

    def read_body(self, limit=None):
        return self._raw

    def read_json(self):
        return self._body


def _clear_caches():
    metrics_mixin._SUMMARY_CACHE.clear()
    metrics_mixin._ESCAPE_CACHE.clear()
    metrics_mixin._ESCAPE_AGG_CACHE.clear()
    metrics_mixin._DEALER_CACHE.clear()
    metrics_mixin._DEALER_EPOCH[0] += 1


def _init_temp_db():
    work = tempfile.mkdtemp(prefix="test_pms_wh_")
    old_db_path, old_data_dir = db.DB_PATH, db.DATA_DIR
    old_local = getattr(db._local, "conn", None)
    old_cfg = metrics_mixin.CONFIG
    db.DATA_DIR = work
    db.DB_PATH = os.path.join(work, "dashboard.db")
    db._local.conn = None
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    metrics_mixin.CONFIG = {
        "pms_root": os.path.join(work, "pms"),
        "pms_upload_dir": os.path.join(work, "upload"),
    }
    _clear_caches()
    return work, conn, (old_db_path, old_data_dir, old_local, old_cfg)


def _cleanup(work, conn, saved):
    try:
        conn.close()
    except Exception:
        pass
    db.DB_PATH, db.DATA_DIR = saved[0], saved[1]
    db._local.conn = saved[2]
    metrics_mixin.CONFIG = saved[3]
    _clear_caches()
    shutil.rmtree(work, ignore_errors=True)


def test_legacy_migration_idempotent():
    work = tempfile.mkdtemp(prefix="test_pms_legacy_")
    try:
        conn = sqlite3.connect(os.path.join(work, "legacy.db"), isolation_level=None)
        conn.row_factory = sqlite3.Row
        # 构造旧结构：无 warehouse_code 列，pms_metric_daily 主键为 (stat_month, stat_date, metric)
        conn.executescript(
            """
            CREATE TABLE pms_meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE pms_line (
                line_key TEXT PRIMARY KEY, export_date TEXT NOT NULL, sheet TEXT, brand TEXT,
                dealer_code TEXT, dealer_name TEXT, region TEXT, sale_org TEXT, order_no TEXT,
                submit_date TEXT, order_type TEXT, part_code TEXT, part_name TEXT,
                qty REAL, amount REAL, buyer TEXT, is_satisfied TEXT, satisfy_mode TEXT,
                satisfy_time TEXT, satisfy_qty REAL, bo_qty REAL, bo_time TEXT,
                close_qty REAL, close_time TEXT, sales_time TEXT, lc TEXT,
                is_controlled TEXT, days_to_sale REAL
            );
            CREATE TABLE pms_metric_daily (
                stat_month TEXT NOT NULL, stat_date TEXT NOT NULL, metric TEXT NOT NULL,
                denom INTEGER, numer INTEGER,
                PRIMARY KEY (stat_month, stat_date, metric)
            );
            INSERT INTO pms_line (line_key, export_date, order_no, submit_date, part_code, qty, satisfy_qty, satisfy_mode, days_to_sale)
            VALUES ('OLD1', '2026-12-20', 'ORD-OLD', '2026-12-20', 'P1', 5, 5, '本地配送中心库存满足', 1);
            INSERT INTO pms_metric_daily (stat_month, stat_date, metric, denom, numer)
            VALUES ('2026-12', '2026-12-20', 'regular_hq', 10, 9);
            """
        )
        pms_ingest.ensure_schema(conn)
        # 再次调用必须幂等
        pms_ingest.ensure_schema(conn)
        metrics.ensure_view(conn)

        line_cols = {r[1] for r in conn.execute("PRAGMA table_info(pms_line)")}
        assert "warehouse_code" in line_cols
        row = conn.execute("SELECT warehouse_code FROM pms_line WHERE line_key='OLD1'").fetchone()
        assert row["warehouse_code"] == "WMWHSE1", dict(row)

        daily_info = list(conn.execute("PRAGMA table_info(pms_metric_daily)"))
        pk_cols = [r[1] for r in sorted([x for x in daily_info if x[5] > 0], key=lambda x: x[5])]
        assert pk_cols == ["warehouse_code", "stat_month", "stat_date", "metric"], pk_cols
        drow = conn.execute("SELECT warehouse_code, denom, numer FROM pms_metric_daily").fetchone()
        assert (drow["warehouse_code"], drow["denom"], drow["numer"]) == ("WMWHSE1", 10, 9)

        # v_pms_calc 应包含 warehouse_code 列
        vrow = conn.execute("SELECT warehouse_code FROM v_pms_calc WHERE line_key='OLD1'").fetchone()
        assert vrow["warehouse_code"] == "WMWHSE1"
        conn.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_upload_attribution_partition_and_query_isolation():
    work, conn, saved = _init_temp_db()
    try:
        # 建两个分公司：辽宁 (WMWHSE2) 和 江苏 (WMWHSE3)
        now = db.now_str()
        conn.execute("INSERT INTO wh_branch(code, name, created_at, updated_at) VALUES('BR-LN','辽宁',?,?)", (now, now))
        ln_id = conn.execute("SELECT id FROM wh_branch WHERE code='BR-LN'").fetchone()["id"]
        conn.execute("INSERT INTO wh_branch(code, name, created_at, updated_at) VALUES('BR-JS','江苏',?,?)", (now, now))
        js_id = conn.execute("SELECT id FROM wh_branch WHERE code='BR-JS'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=? WHERE code='WMWHSE2'", (ln_id,))
        conn.execute("UPDATE wh_warehouse SET branch_id=? WHERE code='WMWHSE3'", (js_id,))

        hq_uid = auth.create_user(conn, "admin", "总部管理", "Pass1234!", role="admin", must_change=0)
        hq_user = dict(conn.execute("SELECT * FROM users WHERE id=?", (hq_uid,)).fetchone())
        ln_uid = auth.create_user(conn, "admin_ln", "辽宁管理", "Pass1234!", role="branch_admin", must_change=0)
        wh.set_user_branch(conn, ln_uid, ln_id)
        js_uid = auth.create_user(conn, "admin_js", "江苏管理", "Pass1234!", role="branch_admin", must_change=0)
        wh.set_user_branch(conn, js_uid, js_id)
        ln_user = dict(conn.execute("SELECT * FROM users WHERE id=?", (ln_uid,)).fetchone())
        js_user = dict(conn.execute("SELECT * FROM users WHERE id=?", (js_uid,)).fetchone())

        # 1) 总部账号未选仓上传应报 400
        hq_handler = DummyHandler(conn, dict(hq_user))
        hq_handler._raw = _make_pms_xlsx([_sample_row("O-HQ", "DHQ", "PHQ")])
        try:
            hq_handler.api_metrics_pms_upload(None, {"export_date": ["2026-12-20"]})
            raise AssertionError("总部未选仓上传应抛出 ApiError(400)")
        except ApiError as exc:
            assert exc.status == 400, exc

        # 2) 分公司账号试图跨仓上传应报 403
        ln_handler = DummyHandler(conn, dict(ln_user))
        ln_handler._raw = _make_pms_xlsx([_sample_row("O-1", "D-LN", "P-LN")])
        try:
            ln_handler.api_metrics_pms_upload(None, {"export_date": ["2026-12-20"], "warehouse_code": ["WMWHSE3"]})
            raise AssertionError("分公司跨仓上传应抛出 ApiError(403)")
        except ApiError as exc:
            assert exc.status == 403, exc

        # 3) 辽宁账号上传：自动归属 WMWHSE2（1 行命中）
        res_ln = ln_handler.api_metrics_pms_upload(None, {"export_date": ["2026-12-20"]})
        assert res_ln["ok"] is True and res_ln["warehouse_code"] == "WMWHSE2" and res_ln["lines"] == 1, res_ln

        # 4) 江苏账号上传相同订单号/备件（2 行，其中 1 行未命中）：归属 WMWHSE3，不覆盖 WMWHSE2
        js_handler = DummyHandler(conn, dict(js_user))
        js_handler._raw = _make_pms_xlsx([
            _sample_row("O-1", "D-JS1", "P-JS1", qty=10, satisfy_qty=10),
            _sample_row("O-2", "D-JS2", "P-JS2", qty=10, satisfy_qty=5),
        ])
        res_js = js_handler.api_metrics_pms_upload(None, {"export_date": ["2026-12-20"]})
        assert res_js["ok"] is True and res_js["warehouse_code"] == "WMWHSE3" and res_js["lines"] == 2, res_js

        # 5) 总部选定 WMWHSE1 上传（1 行）
        hq_wh1 = DummyHandler(conn, {**hq_user, "selected_warehouse": "WMWHSE1"})
        hq_wh1._raw = _make_pms_xlsx([_sample_row("O-1", "D-HQ", "P-HQ")])
        res_hq1 = hq_wh1.api_metrics_pms_upload(None, {"export_date": ["2026-12-20"]})
        assert res_hq1["ok"] is True and res_hq1["warehouse_code"] == "WMWHSE1" and res_hq1["lines"] == 1, res_hq1

        # 校验三仓数据互不覆盖
        counts = dict(conn.execute("SELECT warehouse_code, COUNT(*) FROM pms_line GROUP BY warehouse_code").fetchall())
        assert counts == {"WMWHSE1": 1, "WMWHSE2": 1, "WMWHSE3": 2}, counts

        # 6) 查询与缓存隔离：辽宁只看 1 行、江苏只看 2 行（1 未拦截）、总部全国看 4 行
        s_ln = ln_handler.api_metrics_summary(None, {})
        s_js = js_handler.api_metrics_summary(None, {})
        s_hq = hq_handler.api_metrics_summary(None, {})
        assert s_ln["line_count"] == 1 and s_ln["regular"]["hq"]["numer"] == 1, s_ln
        assert s_js["line_count"] == 2 and s_js["regular"]["hq"]["numer"] == 1 and s_js["regular"]["hq"]["denom"] == 2, s_js
        assert s_hq["line_count"] == 4 and s_hq["regular"]["hq"]["denom"] == 4, s_hq

        e_ln = ln_handler.api_metrics_escape(None, {})
        e_js = js_handler.api_metrics_escape(None, {})
        assert e_ln["kpi"]["escape"] == 0 and e_js["kpi"]["escape"] == 1, (e_ln["kpi"], e_js["kpi"])

        agg_ln = ln_handler.api_metrics_escape_agg(None, {"dim": ["dealer"]})
        agg_js = js_handler.api_metrics_escape_agg(None, {"dim": ["dealer"]})
        assert agg_ln["total"] == 0 and agg_js["total"] == 1, (agg_ln, agg_js)

        lines_ln = ln_handler.api_metrics_lines(None, {})
        lines_js = js_handler.api_metrics_lines(None, {})
        assert lines_ln["total"] == 1 and lines_js["total"] == 2, (lines_ln["total"], lines_js["total"])

        dealers_ln = ln_handler.api_metrics_dealers(None, {"q": ["D-"]})
        dealers_js = js_handler.api_metrics_dealers(None, {"q": ["D-"]})
        ln_codes = {r["dealer_code"] for r in dealers_ln["rows"]}
        js_codes = {r["dealer_code"] for r in dealers_js["rows"]}
        assert "D-LN" in ln_codes and "D-JS1" not in ln_codes, ln_codes
        assert "D-JS1" in js_codes and "D-LN" not in js_codes, js_codes

        # 7) 辽宁重传（变为 3 行）只替换 WMWHSE2，不影响 WMWHSE3 / WMWHSE1
        ln_handler._raw = _make_pms_xlsx([
            _sample_row("O-10", "D-LN", "P-1"),
            _sample_row("O-11", "D-LN", "P-2"),
            _sample_row("O-12", "D-LN", "P-3"),
        ])
        ln_handler.api_metrics_pms_upload(None, {"export_date": ["2026-12-20"]})
        counts2 = dict(conn.execute("SELECT warehouse_code, COUNT(*) FROM pms_line GROUP BY warehouse_code").fetchall())
        assert counts2 == {"WMWHSE1": 1, "WMWHSE2": 3, "WMWHSE3": 2}, counts2
    finally:
        _cleanup(work, conn, saved)


def test_r5_per_warehouse_reconcile_and_finalize_gate():
    work, conn, saved = _init_temp_db()
    try:
        D = "2026-12-20"
        WH2, WH3 = "WMWHSE2", "WMWHSE3"


        # 为 WMWHSE2 写入 PMS 数据与快照；WMWHSE3 不写 PMS
        xlsx = _make_pms_xlsx([
            _sample_row("O-1", "D-LN", "P1", qty=10, satisfy_qty=10, submit_date=D, sales_time="2026-12-20 14:00:00"),
            _sample_row("O-2", "D-LN", "P2", qty=10, satisfy_qty=5, submit_date=D, sales_time="2026-12-20 14:00:00"),
        ])
        path = pms_ingest.save_upload(metrics_mixin.CONFIG, xlsx, day=D, warehouse_code=WH2)
        rep = metrics.scan(conn, metrics_mixin.CONFIG, force=True, warehouse_code=WH2, upload_path=path, export_date=D)
        assert not rep.get("skipped") and rep["warehouse_code"] == WH2

        # 1) WMWHSE2 结算：R5 应为 live_reconcile 且 ok=True
        res2 = engine.run_settle(conn, WH2, D, trigger="manual", operator="tester", now="2026-12-26 09:00:00")
        assert res2["ok"] is True, res2
        r5_2 = {c["name"]: c for c in res2["checks"]["checks"]}["R5_pms_metric_daily"]
        assert r5_2["ok"] is True and not r5_2["not_applicable"] and not r5_2["deferred"], r5_2
        assert "mode=live_reconcile" in r5_2["detail"], r5_2

        # 2) WMWHSE3 无 PMS 快照：R5 应为 not_applicable，ok=None
        res3 = engine.run_settle(conn, WH3, D, trigger="manual", operator="tester", now="2026-12-26 09:00:00")
        r5_3 = {c["name"]: c for c in res3["checks"]["checks"]}["R5_pms_metric_daily"]
        assert r5_3["not_applicable"] is True and r5_3["ok"] is None and not r5_3["deferred"], r5_3

        # 3) 篡改 WMWHSE2 的 pms_metric_daily 快照：R5 判 fail，finalize_blockers 必须拦截
        conn.execute(
            "UPDATE pms_metric_daily SET numer = 99 WHERE warehouse_code=? AND stat_date=? AND metric='regular_hq'",
            (WH2, D),
        )
        res2_bad = engine.run_settle(conn, WH2, D, trigger="manual", operator="tester", now="2026-12-26 09:05:00")
        assert res2_bad["ok"] is True and res2_bad["reconciled"] is False, res2_bad
        r5_bad = {c["name"]: c for c in res2_bad["checks"]["checks"]}["R5_pms_metric_daily"]
        assert r5_bad["ok"] is False and "regular_hq" in r5_bad["detail"], r5_bad
        blockers = engine.finalize_blockers(
            conn, WH2, D, today=datetime.date(2026, 12, 31), now="2026-12-31 09:10:00"
        )
        assert any("R5_pms_metric_daily" in b for b in blockers), blockers
    finally:
        _cleanup(work, conn, saved)


def main():
    tests = [
        ("旧库 PMS 迁移幂等与复合主键", test_legacy_migration_idempotent),
        ("上传账号归属/分区替换/查询缓存隔离", test_upload_attribution_partition_and_query_isolation),
        ("R5 分仓对账匹配、不适用与差异拦 finalize", test_r5_per_warehouse_reconcile_and_finalize_gate),
    ]
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception as exc:
            print("FAIL", name, exc)
            import traceback
            traceback.print_exc()
            return 1
    print("ALL PASS (%d)" % len(tests))
    return 0


if __name__ == "__main__":
    sys.exit(main())
