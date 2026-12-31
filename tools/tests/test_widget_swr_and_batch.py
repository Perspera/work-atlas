# -*- coding: utf-8 -*-
"""widgets SWR 跨线程刷新、batch 批内备忘/慢日志、启动预热与 Phase 3 复合索引单元测试。"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import dashboard_mixin  # noqa: E402
from backend import server  # noqa: E402
from backend.collect import pms_ingest  # noqa: E402
from backend.core import auth, db, warehouses as wh  # noqa: E402
from backend.domain import metrics, rules, widgets  # noqa: E402


def _make_temp_db():
    work = tempfile.mkdtemp(prefix="test_widget_swr_")
    old_db, old_data = db.DB_PATH, db.DATA_DIR
    old_local = getattr(db._local, "conn", None)
    db.DATA_DIR = work
    db.DB_PATH = os.path.join(work, "dashboard.db")
    db._local.conn = None
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    with widgets._CACHE_LOCK:
        widgets._CACHE.clear()
        widgets._INFLIGHT.clear()
    widgets._METRICS_ESCAPE_CACHE.clear()
    return work, conn, (old_db, old_data, old_local)


def _cleanup(work, conn, saved):
    try:
        conn.close()
    except Exception:
        pass
    with widgets._CACHE_LOCK:
        widgets._CACHE.clear()
        widgets._INFLIGHT.clear()
    widgets._METRICS_ESCAPE_CACHE.clear()
    db.DB_PATH, db.DATA_DIR = saved[0], saved[1]
    db._local.conn = saved[2]
    shutil.rmtree(work, ignore_errors=True)


def test_phase3_composite_indexes_created():
    work, conn, saved = _make_temp_db()
    try:
        idx_names = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        expected = {
            "ix_ship_wh_order_date",
            "ix_ship_wh_biz_wave",
            "ix_inbound_wh_recv",
            "ix_inbound_wh_put",
        }
        missing = expected - idx_names
        assert not missing, f"缺少复合索引: {missing}"
    finally:
        _cleanup(work, conn, saved)


def test_swr_background_refresh_uses_own_conn_and_preserves_scope():
    work, conn, saved = _make_temp_db()
    try:
        D = "2026-12-30"
        for wh_code in ("WMWHSE1", "WMWHSE2"):
            conn.execute(
                "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_at) "
                "VALUES(?, 'W1', ?, ?)",
                (D, wh_code, db.now_str()),
            )
        # 插入两仓发运行：WMWHSE1 1 行，WMWHSE2 2 行
        conn.execute(
            "INSERT INTO ship_lines(biz_date, order_date, wave_no, group_no, warehouse_code, part_code, qty, amount, status) "
            "VALUES(?, ?, 'W1', 'G1', 'WMWHSE1', 'P1', 1, 100.0, '已出库')",
            (D, D),
        )
        conn.execute(
            "INSERT INTO ship_lines(biz_date, order_date, wave_no, group_no, warehouse_code, part_code, qty, amount, status) "
            "VALUES(?, ?, 'W1', 'G2', 'WMWHSE2', 'P2', 1, 200.0, '已出库')",
            (D, D),
        )
        conn.execute(
            "INSERT INTO ship_lines(biz_date, order_date, wave_no, group_no, warehouse_code, part_code, qty, amount, status) "
            "VALUES(?, ?, 'W1', 'G3', 'WMWHSE2', 'P3', 1, 300.0, '已出库')",
            (D, D),
        )

        spec = {"dataset": "lines", "metrics": ["rows"], "filter": {}}

        # 安装 WMWHSE1 范围视图并首次计算（命中冷算写入缓存）
        wh.install_codes_scope(conn, ["WMWHSE1"], tables=wh.READ_SCOPE_TABLES)
        v1 = widgets.single_value(conn, D, 1, spec, True, scope="codes:WMWHSE1")
        assert v1["value"] == 1, v1

        # 安装 WMWHSE2 范围视图并首次计算
        wh.install_codes_scope(conn, ["WMWHSE2"], tables=wh.READ_SCOPE_TABLES)
        v2 = widgets.single_value(conn, D, 2, spec, True, scope="codes:WMWHSE2")
        assert v2["value"] == 2, v2

        # 清除视图后往 WMWHSE1 再插入 2 行（总计变为 3 行），WMWHSE2 不变（仍为 2 行）
        wh.clear_session_scope(conn, wh.READ_SCOPE_TABLES)
        for g in ("G1B", "G1C"):
            conn.execute(
                "INSERT INTO ship_lines(biz_date, order_date, wave_no, group_no, warehouse_code, part_code, qty, amount, status) "
                "VALUES(?, ?, 'W1', ?, 'WMWHSE1', 'P1', 1, 100.0, '已出库')",
                (D, D, g),
            )

        # 把 WMWHSE1 的缓存时间戳回拨到 TTL 之外但在 STALE_MAX 之内
        norm = widgets.normalize_spec(spec)
        k1 = widgets._cache_key("kpi", D, 1, norm, True, False, None, None, scope="codes:WMWHSE1")
        with widgets._CACHE_LOCK:
            ts, val = widgets._CACHE[k1]
            widgets._CACHE[k1] = (time.time() - widgets._CACHE_TTL - 5.0, val)

        # 再次请求 WMWHSE1：立即返回旧值 1，同时后台线程独立开连接刷新为 3
        wh.install_codes_scope(conn, ["WMWHSE1"], tables=wh.READ_SCOPE_TABLES)
        stale_out = widgets.single_value(conn, D, 1, spec, True, scope="codes:WMWHSE1")
        assert stale_out["value"] == 1, stale_out

        # 等待后台刷新完成（最多 3 秒）
        deadline = time.time() + 3.0
        refreshed = None
        while time.time() < deadline:
            with widgets._CACHE_LOCK:
                item = widgets._CACHE.get(k1)
                if item and item[1].get("value") == 3:
                    refreshed = item[1]
                    break
            time.sleep(0.05)
        assert refreshed is not None and refreshed["value"] == 3, f"后台 SWR 未刷新: {widgets._CACHE.get(k1)}"

        # 确认 WMWHSE2 缓存值仍为 2，未被串仓污染
        wh.install_codes_scope(conn, ["WMWHSE2"], tables=wh.READ_SCOPE_TABLES)
        v2_after = widgets.single_value(conn, D, 2, spec, True, scope="codes:WMWHSE2")
        assert v2_after["value"] == 2, v2_after
        assert widgets._CACHE_TTL >= 180.0 and widgets._CACHE_STALE_MAX >= 900.0
    finally:
        _cleanup(work, conn, saved)


def test_batch_memo_deduplicates_prev_date_and_escape_cache_ignores_version():
    work, conn, saved = _make_temp_db()
    try:
        D1, D2 = "2026-12-29", "2026-12-30"
        for d in (D1, D2):
            conn.execute(
                "INSERT INTO wave_registry(biz_date, wave_no, created_at) VALUES(?, 'W1', ?)",
                (d, db.now_str()),
            )
            conn.execute(
                "INSERT INTO ship_lines(biz_date, order_date, wave_no, group_no, warehouse_code, part_code, qty, amount, status) "
                "VALUES(?, ?, 'W1', 'G1', 'WMWHSE1', 'P1', 1, 100.0, '已出库')",
                (d, d),
            )
        uid = auth.create_user(conn, "admin", "管理员", "Pass1234!", role="admin", must_change=0)
        user = dict(conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())

        class DummyDash(dashboard_mixin.DashboardMixin):
            def __init__(self, c, u, payload):
                self.conn = c
                self.user = u
                self._payload = payload
                self.out = None

            def require(self, *_a, **_k):
                return None

            def with_amount(self):
                return True

            def form_amount_guard(self, spec):
                return spec

            def read_json(self):
                return self._payload

            def json_out(self, obj, *_a, **_k):
                self.out = obj
                return obj

        prev_calls = [0]
        orig_prev = rules.previous_biz_date

        def counted_prev(c, d):
            prev_calls[0] += 1
            return orig_prev(c, d)

        rules.previous_biz_date = counted_prev
        try:
            payload = {
                "items": [
                    {"widget_type": "kpi", "date": D2, "spec": {"dataset": "lines", "metrics": ["rows"], "compare": True}},
                    {"widget_type": "kpi", "date": D2, "spec": {"dataset": "lines", "metrics": ["amount"], "compare": True}},
                    {"widget_type": "kpi", "date": D2, "spec": {"dataset": "orders", "metrics": ["groups"], "compare": True}},
                ]
            }
            handler = DummyDash(conn, user, payload)
            handler.api_widgets_batch(None, {})
            assert handler.out and len(handler.out["items"]) == 3, handler.out
            assert prev_calls[0] == 1, f"批内 previous_biz_date 应只查 1 次，实际 {prev_calls[0]} 次"
        finally:
            rules.previous_biz_date = orig_prev

        # 验证 _METRICS_ESCAPE_CACHE 不受全局 data_version bump 误杀
        pms_ingest.ensure_schema(conn)
        conn.execute(
            "INSERT INTO pms_line(line_key, warehouse_code, export_date, dealer_code, part_code, submit_date, qty, satisfy_qty, satisfy_mode, days_to_sale) "
            "VALUES('K1', 'WMWHSE1', '2026-12-30', 'D1', 'P1', '2026-12-30', 10, 5, '中心库库存满足', 2)"
        )
        pms_ingest.set_meta(conn, "loaded_at", "2026-12-30 10:00:00")
        metrics.ensure_view(conn)
        d_before = widgets._metrics_escape_data(conn)
        assert d_before.get("ready") is True
        db.bump_version(conn)
        # 确认缓存键未被全局版本变化失效（仍只有 1 条缓存）
        d_after = widgets._metrics_escape_data(conn)
        assert d_after is d_before or d_after == d_before
        assert len(widgets._METRICS_ESCAPE_CACHE) == 1
    finally:
        _cleanup(work, conn, saved)


def test_warmup_prewarms_overview_widgets():
    work, conn, saved = _make_temp_db()
    try:
        D = "2026-12-30"
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, created_at) VALUES(?, 'W1', ?)",
            (D, db.now_str()),
        )
        conn.execute(
            "INSERT INTO ship_lines(biz_date, order_date, wave_no, group_no, warehouse_code, part_code, qty, amount, status) "
            "VALUES(?, ?, 'W1', 'G1', 'WMWHSE1', 'P1', 1, 100.0, '已出库')",
            (D, D),
        )
        layout = {
            "widgets": [
                {"id": "w1", "type": "kpi", "spec": {"dataset": "lines", "metrics": ["rows"]}},
                {"id": "w2", "type": "bar", "spec": {"dataset": "orders", "dimension": "zone", "metrics": ["groups"]}},
            ]
        }
        conn.execute(
            "INSERT OR REPLACE INTO dashboards(page_key, owner_user_id, name, visibility, is_default, layout_json, updated_at) "
            "VALUES('overview', NULL, '总览', 'public', 1, ?, ?)",
            (json.dumps(layout, ensure_ascii=False), db.now_str()),
        )
        with widgets._CACHE_LOCK:
            widgets._CACHE.clear()
        server.warmup_caches_once(db.DB_PATH)
        with widgets._CACHE_LOCK:
            assert len(widgets._CACHE) >= 2, f"启动预热应写入默认首页组件缓存，当前 {len(widgets._CACHE)}"
    finally:
        _cleanup(work, conn, saved)


def main():
    tests = [
        ("Phase 3 复合索引幂等创建", test_phase3_composite_indexes_created),
        ("SWR 后台刷新独立连接与分仓隔离", test_swr_background_refresh_uses_own_conn_and_preserves_scope),
        ("batch 批内备忘去重与 escape 缓存抗版本误杀", test_batch_memo_deduplicates_prev_date_and_escape_cache_ignores_version),
        ("启动预热填充 overview 默认布局组件缓存", test_warmup_prewarms_overview_widgets),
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
