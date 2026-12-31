# -*- coding: utf-8 -*-
"""指标监控缓存键范围的离线回归测试。

验证 api/metrics_mixin.py 的三处缓存键（summary / 经销商全集 / 本地拦截分析）：
1. 全局 data_version 被 DM 等无关写入 bump 后，同一数据仍命中缓存；
2. PMS 数据 loaded_at 变化后缓存失效并重算；
3. 经销商保存/批量保存、新品清单导入的显式失效路径仍生效。

只用临时 SQLite，不读写 data/dashboard.db；不依赖 pytest。
运行：.venv\\Scripts\\python.exe tools\\tests\\test_metrics_cache_scope.py -q
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import metrics_mixin  # noqa: E402
from backend.collect import pms_ingest  # noqa: E402
from backend.core import db  # noqa: E402
from backend.domain import metrics  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def clear_metrics_caches():
    metrics_mixin._SUMMARY_CACHE.clear()
    metrics_mixin._ESCAPE_CACHE.clear()
    metrics_mixin._ESCAPE_AGG_CACHE.clear()
    metrics_mixin._DEALER_CACHE.clear()
    metrics_mixin._DEALER_EPOCH[0] += 1


def insert_line(conn, line_key, dealer_code, dealer_name, part_code, qty, satisfy_qty):
    conn.execute(
        "INSERT INTO pms_line ("
        "line_key, export_date, sheet, brand, dealer_code, dealer_name, region, sale_org, "
        "order_no, submit_date, order_type, part_code, part_name, qty, amount, buyer, "
        "is_satisfied, satisfy_mode, satisfy_time, satisfy_qty, bo_qty, bo_time, "
        "close_qty, close_time, sales_time, lc, is_controlled, days_to_sale"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            line_key, "2026-11-22", "Sheet1", "品牌A", dealer_code, dealer_name, "区域",
            "品牌事业部", "ORD-" + line_key, "2026-11-20", "正常", part_code, "件" + part_code,
            qty, 100.0, "buyer", "是", "本地配送中心库存满足", "2026-11-21 10:00:00",
            satisfy_qty, 0.0, "", 0.0, "", "", "", "否", 1,
        ),
    )


class Dummy(metrics_mixin.MetricsMixin):
    """模拟请求处理器：只提供 MetricsMixin 需要的字段/方法。"""


def main():
    work = tempfile.mkdtemp(prefix="metrics_cache_scope_")
    db_path = os.path.join(work, "dashboard.db")
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row

    old_config = metrics_mixin.CONFIG
    real_summary = metrics.summary
    real_escape = metrics.escape_analysis
    real_groups = metrics.escape_groups
    real_amount = metrics.escape_amount
    calls = {"summary": 0, "escape": 0, "groups": 0, "amount": 0}

    try:
        metrics_mixin.CONFIG = {
            "pms_root": os.path.join(work, "pms"),
            "pms_upload_dir": os.path.join(work, "upload"),
        }

        # 最小库：meta 用于 db.get_version/bump_version；pms_* 由 ensure_schema 建。
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE group_members (group_id INTEGER, user_id INTEGER)")
        conn.execute("CREATE TABLE group_permissions (group_id INTEGER, perm_code TEXT, effect TEXT)")
        conn.execute("CREATE TABLE user_permissions (user_id INTEGER, perm_code TEXT, effect TEXT)")
        conn.execute(
            "INSERT INTO user_permissions(user_id, perm_code, effect) "
            "VALUES(1, 'scope.all_warehouses', 'allow')"
        )
        conn.execute(
            "CREATE TABLE wh_warehouse (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, "
            "name TEXT, schema_name TEXT, enabled INTEGER DEFAULT 1, priority INTEGER, "
            "branch_id INTEGER, created_at TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority) "
            "VALUES('WMWHSE1', '默认仓', 'wmwhse1', 1, 1)"
        )
        pms_ingest.ensure_schema(conn)
        insert_line(conn, "L1", "D1", "经销商一", "P1", 10, 10)
        pms_ingest.set_meta(conn, "export_date", "2026-11-22")
        pms_ingest.set_meta(conn, "loaded_at", "2026-11-22 10:00:00")
        pms_ingest.set_meta(conn, "source_kind", "pms")
        metrics.ensure_view(conn)
        clear_metrics_caches()

        def wrap(name, real):
            def wrapped(*args, **kwargs):
                calls[name] += 1
                return real(*args, **kwargs)
            return wrapped

        metrics.summary = wrap("summary", real_summary)
        metrics.escape_analysis = wrap("escape", real_escape)
        metrics.escape_groups = wrap("groups", real_groups)
        metrics.escape_amount = wrap("amount", real_amount)

        dummy = Dummy()
        dummy.conn = conn
        dummy.user = {"id": 1, "username": "tester", "role": "admin"}
        dummy.require = lambda *_a, **_k: None
        dummy.last_out = None

        def json_out(payload, *_a, **_k):
            dummy.last_out = payload
            return payload

        dummy.json_out = json_out
        dummy.client_ip = lambda: "127.0.0.1"
        dummy._raw = b""
        dummy.read_body = lambda limit=None: dummy._raw
        dummy._body = {}
        dummy.read_json = lambda: dummy._body

        def call(name, *args):
            return getattr(dummy, name)(None, *args)

        def call_dealers():
            stmts = []
            conn.set_trace_callback(stmts.append)
            try:
                result = call("api_metrics_dealers", {"q": [""]})
            finally:
                conn.set_trace_callback(None)
            return result, stmts

        def dealer_universe_ran(stmts):
            # 命中缓存时仍会为了拼缓存键执行 data_date（轻量 SELECT MAX(export_date)），
            # 这里只盯经销商全集那条重 SQL（_DEALER_UNIVERSE 以 WITH seen AS 开头）。
            return any("WITH seen AS" in sql for sql in stmts)

        def call_summary():
            return call("api_metrics_summary", {})

        def call_escape():
            return call("api_metrics_escape", {})

        def call_groups():
            return call("api_metrics_escape_agg", {"dim": ["dealer"], "page": ["1"], "size": ["20"]})

        def call_amount():
            return call("api_metrics_escape_agg", {"dim": ["amount"], "page": ["1"], "size": ["20"]})

        def fill_all():
            s = call_summary()
            e = call_escape()
            g = call_groups()
            a = call_amount()
            d, _stmts = call_dealers()
            return s, e, g, a, d

        # ---------------------------------------------------------- 1. 全局版本 bump 不误杀
        s1, e1, g1, a1, d1 = fill_all()
        check("首次请求四项计算各执行一次",
              calls == {"summary": 1, "escape": 1, "groups": 1, "amount": 1}, calls)
        check("summary 可算出首行", s1.get("line_count") == 1, s1.get("line_count"))
        check("escape 可算出首行", (e1.get("kpi") or {}).get("base") == 1, e1.get("kpi"))
        check("经销商全集可算出首行", d1.get("total") == 1, d1.get("total"))

        s_key = metrics_mixin._SUMMARY_CACHE["hit"][0]
        e_key = metrics_mixin._ESCAPE_CACHE["hit"][0]
        agg_keys = set(metrics_mixin._ESCAPE_AGG_CACHE)
        dealer_key = metrics_mixin._DEALER_CACHE["hit"][0]
        epoch_before = metrics_mixin._DEALER_EPOCH[0]
        version_before = db.get_version(conn)
        db.bump_version(conn)
        version_after = db.get_version(conn)
        check("手动 bump_version 确实推进全局版本", version_after == version_before + 1,
              (version_before, version_after))

        s2 = call_summary()
        e2 = call_escape()
        g2 = call_groups()
        a2 = call_amount()
        d2, dealer_stmts = call_dealers()
        check("全局版本 bump 后 summary 仍命中（不重算）",
              calls["summary"] == 1 and s2 == s1, calls)
        check("全局版本 bump 后 escape 仍命中（不重算）",
              calls["escape"] == 1 and e2 == e1, calls)
        check("全局版本 bump 后 escape_agg 两类维度仍命中",
              calls["groups"] == 1 and calls["amount"] == 1 and g2 == g1 and a2 == a1, calls)
        check("全局版本 bump 后经销商全集仍命中（不执行全集 SQL）",
              not dealer_universe_ran(dealer_stmts) and d2 == d1, dealer_stmts)
        check("summary 缓存键不含全局版本",
              metrics_mixin._SUMMARY_CACHE["hit"][0] == s_key
              and len(s_key) == 4 and s_key[0] == "2026-11-22"
              and s_key[1] == "2026-11-22 10:00:00", s_key)
        check("escape 缓存键不含全局版本",
              metrics_mixin._ESCAPE_CACHE["hit"][0] == e_key
              and e_key == ("2026-11-22", "2026-11-22 10:00:00"), e_key)
        check("escape_agg 缓存键继承自 escape 键",
              set(metrics_mixin._ESCAPE_AGG_CACHE) == agg_keys, list(metrics_mixin._ESCAPE_AGG_CACHE))
        check("经销商全集缓存键保留 day/loaded_at/epoch 且不含全局版本",
              metrics_mixin._DEALER_CACHE["hit"][0] == dealer_key
              and dealer_key == ("2026-11-22", "2026-11-22 10:00:00", epoch_before), dealer_key)

        # ---------------------------------------------------------- 2. loaded_at 变化失效重算
        insert_line(conn, "L2", "D2", "经销商二", "P2", 10, 5)
        pms_ingest.set_meta(conn, "loaded_at", "2026-11-22 11:00:00")
        before_counts = dict(calls)
        s3 = call_summary()
        e3 = call_escape()
        g3 = call_groups()
        a3 = call_amount()
        d3, dealer_stmts = call_dealers()
        check("loaded_at 变化后 summary 重算",
              calls["summary"] == before_counts["summary"] + 1 and s3.get("line_count") == 2,
              (calls, s3.get("line_count")))
        check("loaded_at 变化后 escape 重算并反映新行",
              calls["escape"] == before_counts["escape"] + 1
              and (e3.get("kpi") or {}).get("base") == 2
              and (e3.get("kpi") or {}).get("hit") == 1, e3.get("kpi"))
        check("loaded_at 变化后 escape_agg 两类维度重算",
              calls["groups"] == before_counts["groups"] + 1
              and calls["amount"] == before_counts["amount"] + 1,
              calls)
        check("loaded_at 变化后经销商全集重算并包含新经销商",
              dealer_universe_ran(dealer_stmts)
              and d3.get("total") == 2
              and {r["dealer_code"] for r in d3.get("rows") or []} == {"D1", "D2"},
              (dealer_stmts, d3.get("total")))
        check("数据变化后缓存键跟随 loaded_at 更新",
              metrics_mixin._SUMMARY_CACHE["hit"][0][1] == "2026-11-22 11:00:00"
              and metrics_mixin._ESCAPE_CACHE["hit"][0][1] == "2026-11-22 11:00:00"
              and metrics_mixin._DEALER_CACHE["hit"][0][1] == "2026-11-22 11:00:00")

        # ---------------------------------------------------------- 3a. 单店保存显式失效
        fill_all()
        epoch_before = metrics_mixin._DEALER_EPOCH[0]
        before_counts = dict(calls)
        dummy._body = {
            "dealer_code": "D1", "dealer_name": "经销商一",
            "region_group": "区域一", "owner": "新负责人",
        }
        saved = call("api_metrics_dealer_save", {})
        check("单店保存成功", saved.get("ok") is True, saved)
        check("单店保存清空 summary/escape/escape_agg/dealer 缓存",
              not metrics_mixin._SUMMARY_CACHE and not metrics_mixin._ESCAPE_CACHE
              and not metrics_mixin._ESCAPE_AGG_CACHE and not metrics_mixin._DEALER_CACHE)
        check("单店保存推进 dealer epoch",
              metrics_mixin._DEALER_EPOCH[0] == epoch_before + 1,
              (epoch_before, metrics_mixin._DEALER_EPOCH[0]))
        s4 = call_summary()
        check("单店保存后 summary 立即重算并反映新负责人",
              calls["summary"] == before_counts["summary"] + 1
              and any(o.get("owner") == "新负责人" for o in s4.get("owners") or []),
              (calls, s4.get("owners")))
        e4 = call_escape()
        check("单店保存后 escape 重算",
              calls["escape"] == before_counts["escape"] + 1 and bool(e4), calls)
        g4 = call_groups()
        a4 = call_amount()
        check("单店保存后 escape_agg 两类维度重算",
              calls["groups"] == before_counts["groups"] + 1
              and calls["amount"] == before_counts["amount"] + 1, calls)
        d4, dealer_stmts = call_dealers()
        check("单店保存后经销商全集重算并立即返回新负责人",
              dealer_universe_ran(dealer_stmts)
              and any(r["dealer_code"] == "D1" and r["owner"] == "新负责人"
                      for r in d4.get("rows") or []),
              (dealer_stmts, d4.get("rows")))

        # ---------------------------------------------------------- 3b. 批量保存显式失效
        fill_all()
        epoch_before = metrics_mixin._DEALER_EPOCH[0]
        before_counts = dict(calls)
        dummy._body = {"codes": ["D2"], "owner": "批量负责人"}
        bulk = call("api_metrics_dealer_bulk", {})
        check("批量保存成功", bulk.get("ok") is True and bulk.get("updated") == 1, bulk)
        check("批量保存清空 summary/escape/escape_agg/dealer 缓存",
              not metrics_mixin._SUMMARY_CACHE and not metrics_mixin._ESCAPE_CACHE
              and not metrics_mixin._ESCAPE_AGG_CACHE and not metrics_mixin._DEALER_CACHE)
        check("批量保存推进 dealer epoch",
              metrics_mixin._DEALER_EPOCH[0] == epoch_before + 1,
              (epoch_before, metrics_mixin._DEALER_EPOCH[0]))
        s5 = call_summary()
        check("批量保存后 summary 立即重算并反映新负责人",
              calls["summary"] == before_counts["summary"] + 1
              and any(o.get("owner") == "批量负责人" for o in s5.get("owners") or []),
              (calls, s5.get("owners")))
        e5 = call_escape()
        check("批量保存后 escape 重算",
              calls["escape"] == before_counts["escape"] + 1 and bool(e5), calls)
        g5 = call_groups()
        a5 = call_amount()
        check("批量保存后 escape_agg 两类维度重算",
              calls["groups"] == before_counts["groups"] + 1
              and calls["amount"] == before_counts["amount"] + 1, calls)
        d5, dealer_stmts = call_dealers()
        check("批量保存后经销商全集重算并立即返回新负责人",
              dealer_universe_ran(dealer_stmts)
              and any(r["dealer_code"] == "D2" and r["owner"] == "批量负责人"
                      for r in d5.get("rows") or []),
              (dealer_stmts, d5.get("rows")))

        # ---------------------------------------------------------- 3c. 新品清单导入显式失效
        fill_all()
        before_counts = dict(calls)
        dealer_hit_before = metrics_mixin._DEALER_CACHE.get("hit")
        loaded_before = pms_ingest.meta(conn, "loaded_at")
        version_before = db.get_version(conn)
        check("导入前 summary 新品清单为空",
              (metrics_mixin._SUMMARY_CACHE["hit"][1].get("newpart") or {}).get("list_count") == 0,
              metrics_mixin._SUMMARY_CACHE["hit"][1].get("newpart"))
        dummy._raw = "备件编码,备件名称,清单月份\nP1,件一,2026-11\n".encode("utf-8-sig")
        dummy.last_out = None
        call("api_metrics_newpart_import", {})
        imported = dummy.last_out or {}
        check("新品清单导入成功", imported.get("ok") is True and imported.get("count") == 1, imported)
        check("新品导入不改变 loaded_at / 全局版本（真实依赖必须靠显式失效）",
              pms_ingest.meta(conn, "loaded_at") == loaded_before
              and db.get_version(conn) == version_before)
        check("新品导入清空 summary/escape/escape_agg 缓存",
              not metrics_mixin._SUMMARY_CACHE and not metrics_mixin._ESCAPE_CACHE
              and not metrics_mixin._ESCAPE_AGG_CACHE)
        check("新品导入不误清经销商全集缓存",
              metrics_mixin._DEALER_CACHE.get("hit") is dealer_hit_before)
        s6 = call_summary()
        newpart = s6.get("newpart") or {}
        check("新品导入后 summary 重算并反映新清单",
              calls["summary"] == before_counts["summary"] + 1
              and newpart.get("list_count") == 1
              and newpart.get("list_month") == "2026-11", newpart)
        e6 = call_escape()
        check("新品导入后 escape 重算并反映新品剔除",
              calls["escape"] == before_counts["escape"] + 1
              and (e6.get("kpi") or {}).get("base") == 1
              and (e6.get("kpi") or {}).get("hit") == 0, e6.get("kpi"))
        g6 = call_groups()
        a6 = call_amount()
        check("新品导入后 escape_agg 两类维度重算",
              calls["groups"] == before_counts["groups"] + 1
              and calls["amount"] == before_counts["amount"] + 1, calls)
        d6, dealer_stmts = call_dealers()
        check("新品导入后经销商全集仍命中缓存（不执行全集 SQL）",
              not dealer_universe_ran(dealer_stmts) and d6 == d5, dealer_stmts)

        # 防止未使用变量被误读：确认各次重算拿到的是独立 payload 且是合法 JSON
        for payload in (s1, s3, s4, s5, s6, e1, e3, e4, e5, e6, g1, g3, g4, g5, g6, a1, a3, a4, a5, a6):
            json.dumps(payload, ensure_ascii=False)
    finally:
        conn.set_trace_callback(None)
        metrics.summary = real_summary
        metrics.escape_analysis = real_escape
        metrics.escape_groups = real_groups
        metrics.escape_amount = real_amount
        metrics_mixin.CONFIG = old_config
        clear_metrics_caches()
        conn.close()
        shutil.rmtree(work, ignore_errors=True)

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
