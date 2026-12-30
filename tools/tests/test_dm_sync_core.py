# -*- coding: utf-8 -*-
"""dm_sync 核心单测：manifest/SQL 静态校验、规范化、重试熔断、MCP/云客户端。"""
import datetime as dt
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from tools.dm_sync import cloud_client, logging_util, mcp_client, normalize, registry, resilience, runner  # noqa: E402
from tools.dm_sync.resilience import CircuitBreaker, FatalRemoteError, RetryPolicy, TransientRemoteError, call_with_retry  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    print("== 注册表 / manifest ==")
    queries = registry.discover_queries()
    by_code = {q["manifest"]["code"]: q for q in queries}
    check("发现五个注册查询（2 增量 + 3 快照）",
          set(by_code) == {"ship_tracking", "receipt_putaway", "unreceived_balance", "box_status", "box_unshipped"},
          str(sorted(by_code)))
    _wh1 = registry.warehouse_by_code(registry.load_warehouses(), "WMWHSE1")
    _literal_cmp = re.compile(r"'[^']*'\s*<=\s*'[^']*'")
    for _code in ("unreceived_balance", "box_status", "box_unshipped"):
        _sql = registry.render_sql(by_code[_code]["manifest"], by_code[_code]["sql_template"], _wh1,
                                   "2026-12-16 14:05:00", "2026-12-30 14:05:00")
        check("快照 SQL %s 可渲染且不含字符串常量大小比较" % _code,
              not _literal_cmp.search(_sql))
    ship = by_code["ship_tracking"]
    inb = by_code["receipt_putaway"]
    check("发运 39 列", len(ship["manifest"]["columns"]) == 39 and ship["manifest"]["columns"][0] == "订单日期")
    check("收货 28 列（追加外部单号、库区编码、库区）",
          len(inb["manifest"]["columns"]) == 28 and inb["manifest"]["columns"][-3:] == ["外部单号", "库区编码", "库区"])
    check("发运重命名 WMS单号→wms单号", ship["manifest"]["column_map"]["WMS单号"] == "wms单号")
    check("收货 key_fields 用规范名 lpn", "lpn" in inb["manifest"]["key_fields"])
    check("发运 key_fields 来自 columns", all(x in ship["manifest"]["columns"] for x in ship["manifest"]["key_fields"]))
    warehouses = registry.load_warehouses()
    check("仓库种子 16 个", len(warehouses) == 16, str(len(warehouses)))
    check("仓库 ds_id 全为 5", all(w["ds_id"] == 5 for w in warehouses))
    check("仓库 schema 16 个唯一", len({w["schema"] for w in warehouses}) == 16)
    ws = "2026-12-01 00:00:00"
    we = "2026-12-11 00:00:00"
    rendered_ship = registry.render_sql(ship["manifest"], ship["sql_template"], warehouses[0], ws, we)
    check("发运渲染无占位符", "{" not in rendered_ship and "}" not in rendered_ship)
    check("发运渲染含 schema/窗口", "FROM wmswh1.SODETAIL OD" in rendered_ship and ws in rendered_ship and we in rendered_ship)
    check("发运渲染无截断", "FETCH FIRST" not in rendered_ship.upper() and "ROWNUM" not in rendered_ship.upper())
    rendered_inb = registry.render_sql(inb["manifest"], inb["sql_template"], warehouses[3], ws, we)
    check("收货渲染无占位符", "{" not in rendered_inb and "}" not in rendered_inb)
    check("收货模板使用 schema 占位", "wmswh4" in rendered_inb and "wmswh4.INVTRAN" in rendered_inb)
    check("收货模板去重包装", "ROW_NUMBER() OVER" in rendered_inb and "WHERE b.rn = 1" in rendered_inb)
    check("收货模板同时覆盖上架时间窗口", "C.date3 >= TO_DATE('%s'" % ws in rendered_inb)

    print("== SQL 安全校验 ==")
    bad_cases = [
        ("分号多语句", "SELECT 1; SELECT 2", True),
        ("注释", "SELECT 1 -- x", True),
        ("写入关键字", "DELETE FROM ship_lines", True),
        ("硬编码 schema", "SELECT * FROM wmswh1.INVTRAN", True),
        ("行数截断", "SELECT * FROM x FETCH FIRST 1 ROWS ONLY", True),
        ("未知占位符", "SELECT '{foo}' FROM {schema}", True),
        ("缺占位符", "SELECT 1", True),
    ]
    for label, sql, require in bad_cases:
        try:
            registry.validate_sql(sql, require_placeholders=require, where=label)
            check("拒绝：" + label, False, "未抛错")
        except registry.RegistryError:
            check("拒绝：" + label, True)
    try:
        registry.validate_sql("SELECT REPLACE('a', ';', '') AS x FROM {schema} WHERE d >= '{window_start}' AND d < '{window_end}'", where="string-semi")
        check("允许字符串字面量内分号", True)
    except registry.RegistryError as exc:
        check("允许字符串字面量内分号", False, str(exc))

    print("== 窗口 / run_id / 统计 ==")
    w1, w2 = runner.resolve_window(ship["manifest"], now="2026-12-11 00:00:00")
    check("默认窗口 10 天", w1 == "2026-12-01 00:00:00" and w2 == "2026-12-11 00:00:00", "%s~%s" % (w1, w2))
    try:
        runner.resolve_window(ship["manifest"], "2026-11-01 00:00:00", "2026-12-11 00:00:00")
        check("超长窗口拒绝", False, "未抛错")
    except runner.RunnerError:
        check("超长窗口拒绝", True)
    rid1 = runner.compute_run_id("ship_tracking", "WMWHSE1", "wmswh1", ws, we, "a" * 64)
    rid2 = runner.compute_run_id("ship_tracking", "WMWHSE1", "wmswh1", ws, we, "a" * 64)
    rid3 = runner.compute_run_id("ship_tracking", "WMWHSE1", "wmswh1", ws, we, "a" * 64, "retry")
    check("run_id 确定性且符合台账正则", rid1 == rid2 and rid1 != rid3 and len(rid1) >= 8 and rid1.startswith("dm-"), rid1)
    stats = runner.duplicate_stats([{"a": "1", "b": "x"}, {"a": "1", "b": "x"}, {"a": "2", "b": "x"}], ["a", "b"])
    check("重复键统计", stats["duplicate_key_groups"] == 1 and stats["duplicate_excess_rows"] == 1 and stats["max_group_size"] == 2, stats)

    print("== 默认窗口策略（warehouses.json / resolve_window） ==")
    wy = {w["code"]: w for w in warehouses}
    expected_policy = {"WMWHSE1": {"ship_tracking": 10, "receipt_putaway": 10}}
    for code in wy:
        expected_policy.setdefault(code, {"ship_tracking": 2, "receipt_putaway": 5})
    check("16 仓均配置 default_window_days：WMWHSE1 10/10，其余 15 仓 2/5",
          set(wy) == set(expected_policy)
          and all(wy[c].get("default_window_days") == expected_policy[c] for c in wy),
          {c: wy[c].get("default_window_days") for c in wy})
    policy_ok = True
    for w in warehouses:
        for q in (ship, inb):
            d = w["default_window_days"][q["manifest"]["code"]]
            policy_ok = policy_ok and isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= q["manifest"]["max_window_days"]
    check("所有仓库默认窗口天数不超过 manifest.max_window_days(10)", policy_ok)
    NOW = "2026-12-11 00:00:00"

    def rw(query, wh, **kw):
        return runner.resolve_window(query["manifest"], now=kw.pop("now", NOW), warehouse=wh, **kw)

    w1, w2 = rw(ship, wy["WMWHSE1"])
    check("默认窗口：WMWHSE1 发运 10 天 [now-10d, now]", (w1, w2) == ("2026-12-01 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(inb, wy["WMWHSE1"])
    check("默认窗口：WMWHSE1 收货 10 天 [now-10d, now]", (w1, w2) == ("2026-12-01 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(ship, wy["WMWHSE2"])
    check("默认窗口：WMWHSE2 发运 2 天 [now-2d, now]", (w1, w2) == ("2026-12-09 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(inb, wy["WMWHSE2"])
    check("默认窗口：WMWHSE2 收货 5 天 [now-5d, now]", (w1, w2) == ("2026-12-06 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(ship, wy["WMWHSE17"])
    check("默认窗口：WMWHSE17 发运 2 天", (w1, w2) == ("2026-12-09 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(inb, wy["WMWHSE17"])
    check("默认窗口：WMWHSE17 收货 5 天", (w1, w2) == ("2026-12-06 00:00:00", NOW), (w1, w2))
    w1, w2 = runner.resolve_window(ship["manifest"], now=NOW)
    check("旧签名（不传 warehouse）仍用 manifest.window_days=10", (w1, w2) == ("2026-12-01 00:00:00", NOW), (w1, w2))
    no_policy = {k: v for k, v in wy["WMWHSE1"].items() if k != "default_window_days"}
    w1, w2 = rw(ship, no_policy)
    check("仓库未配置 default_window_days 时回退 manifest.window_days",
          (w1, w2) == ("2026-12-01 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(ship, dict(wy["WMWHSE2"], default_window_days={"receipt_putaway": 5}))
    check("仓库策略未覆盖该查询时回退 manifest.window_days",
          (w1, w2) == ("2026-12-01 00:00:00", NOW), (w1, w2))

    w1, w2 = rw(ship, wy["WMWHSE2"], window_start="2026-12-10 08:30:00", window_end="2026-12-11 09:15:00")
    check("显式 start+end 原样生效（WMWHSE2 发运，即使短于策略）",
          (w1, w2) == ("2026-12-10 08:30:00", "2026-12-11 09:15:00"), (w1, w2))
    w1, w2 = rw(inb, wy["WMWHSE17"], window_start="2026-12-01 00:00:00", window_end=NOW)
    check("显式 10 天窗口仍允许（WMWHSE17 收货，上限 max_window_days）",
          (w1, w2) == ("2026-12-01 00:00:00", NOW), (w1, w2))
    w1, w2 = rw(ship, wy["WMWHSE2"], window_end="2026-12-11 12:00:00")
    check("仅显式 end：WMWHSE2 发运 start = end - 2 天",
          (w1, w2) == ("2026-12-09 12:00:00", "2026-12-11 12:00:00"), (w1, w2))
    w1, w2 = rw(inb, wy["WMWHSE2"], window_end="2026-12-11 12:00:00")
    check("仅显式 end：WMWHSE2 收货 start = end - 5 天",
          (w1, w2) == ("2026-12-06 12:00:00", "2026-12-11 12:00:00"), (w1, w2))
    w1, w2 = rw(inb, wy["WMWHSE1"], window_end="2026-12-11 12:00:00")
    check("仅显式 end：WMWHSE1 收货 start = end - 10 天",
          (w1, w2) == ("2026-12-01 12:00:00", "2026-12-11 12:00:00"), (w1, w2))
    w1, w2 = rw(ship, wy["WMWHSE2"], window_start="2026-12-10 06:00:00", now="2026-12-11 06:00:00")
    check("仅显式 start：WMWHSE2 发运 end 仍为 now、start 原样",
          (w1, w2) == ("2026-12-10 06:00:00", "2026-12-11 06:00:00"), (w1, w2))
    try:
        rw(ship, wy["WMWHSE2"], window_start="2026-11-20 00:00:00")
        check("仓库策略下超长显式窗口仍被 max_window_days 拒绝", False, "未抛错")
    except runner.RunnerError as exc:
        check("仓库策略下超长显式窗口仍被 max_window_days 拒绝", "max_window_days=10" in str(exc), str(exc))
    try:
        rw(ship, dict(wy["WMWHSE2"], default_window_days={"ship_tracking": 11}))
        check("仓库默认天数超过 max_window_days 明确拒绝", False, "未抛错")
    except runner.RunnerError as exc:
        msg = str(exc)
        check("仓库默认天数超过 max_window_days 明确拒绝",
              "max_window_days=10" in msg and "WMWHSE2" in msg and "ship_tracking" in msg, msg)
    for bad_days, label in ((0, "非正"), (-1, "负数"), (True, "布尔"), ("2", "非整数")):
        bad_wh = dict(wy["WMWHSE2"], default_window_days={"ship_tracking": bad_days})
        try:
            runner.resolve_window(ship["manifest"], now=NOW, warehouse=bad_wh)
            check("仓库默认天数非法被拒绝：" + label, False, "未抛错")
        except runner.RunnerError:
            check("仓库默认天数非法被拒绝：" + label, True)
    base_wh = dict(wy["WMWHSE2"])
    base_wh.pop("default_window_days", None)
    for bad_policy, label in (
        ([], "数组"),
        ({}, "空对象"),
        ({"ship_tracking": 0}, "0 天"),
        ({"ship_tracking": 91}, "91 天"),
        ({"ship_tracking": True}, "布尔"),
        ({"ship_tracking": "5"}, "字符串"),
        ({"ship_tracking": 5.0}, "浮点"),
        ({"Bad-Code": 5}, "非法 query code"),
    ):
        try:
            registry.validate_warehouses([dict(base_wh, default_window_days=bad_policy)])
            check("validate_warehouses 拒绝非法 default_window_days：" + label, False, "未抛错")
        except registry.RegistryError:
            check("validate_warehouses 拒绝非法 default_window_days：" + label, True)
    try:
        ok_whs = registry.validate_warehouses([
            base_wh,
            dict(base_wh, code="WMWHSE9", schema="wmswh9",
                 default_window_days={"ship_tracking": 2, "receipt_putaway": 5}),
        ])
        check("validate_warehouses 允许省略或合法配置 default_window_days", len(ok_whs) == 2)
    except registry.RegistryError as exc:
        check("validate_warehouses 允许省略或合法配置 default_window_days", False, str(exc))

    print("== run_sync 任务窗口按 (query, warehouse) 生成 ==")

    class _EmptyMcpClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def initialize(self):
            return {"name": "empty-fake"}

        def query_direct(self, sql, ds_id, max_rows, timeout=None):
            return []

    wlogger = logging.getLogger("dm_sync_window_test")
    wlogger.handlers.clear()
    wlogger.addHandler(logging.NullHandler())
    wlogger.propagate = False

    def sync_tasks(**kwargs):
        res = runner.run_sync(dry_run=True, dm_client_factory=lambda timeout: _EmptyMcpClient(timeout),
                              logger=wlogger, **kwargs)
        return res, {(t["query_code"], t["warehouse_code"]): t for t in res["tasks"]}

    fixed_now = dt.datetime(2026, 12, 11, 0, 0, 0)
    res_all, by_key = sync_tasks(now=fixed_now)
    expected_pairs = {(q, w["code"]) for q in ("ship_tracking", "receipt_putaway") for w in warehouses}
    check("run_sync dry-run 生成 32 个任务且全部成功",
          res_all["summary"] == {"tasks": 32, "ok": 32, "failed": 0} and set(by_key) == expected_pairs,
          res_all["summary"])
    mismatches = []
    for (qcode, wcode), task in by_key.items():
        days = 10 if wcode == "WMWHSE1" else (2 if qcode == "ship_tracking" else 5)
        exp_start = (fixed_now - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        if (task["window_start"], task["window_end"]) != (exp_start, "2026-12-11 00:00:00"):
            mismatches.append((qcode, wcode, task["window_start"], task["window_end"]))
    check("run_sync 默认窗口：WMWHSE1 发运/收货 10 天；其他仓发运 2 天、收货 5 天；end=now",
          not mismatches, mismatches[:5])
    res_snap, snap_key = sync_tasks(now=fixed_now, query_codes=["box_status"], warehouse_codes=["WMWHSE1"])
    check("run_sync 仅显式指定快照查询才生成快照任务",
          res_snap["summary"] == {"tasks": 1, "ok": 1, "failed": 0}
          and set(snap_key) == {("box_status", "WMWHSE1")}, res_snap["summary"])

    _, by_end = sync_tasks(now=fixed_now, query_codes=["ship_tracking", "receipt_putaway"],
                           warehouse_codes=["WMWHSE1", "WMWHSE2"], window_end="2026-12-11 12:00:00")
    got_end = {k: (v["window_start"], v["window_end"]) for k, v in by_end.items()}
    check("run_sync 仅显式 end：各任务 start = end - 各自策略天数",
          got_end == {
              ("ship_tracking", "WMWHSE1"): ("2026-12-01 12:00:00", "2026-12-11 12:00:00"),
              ("receipt_putaway", "WMWHSE1"): ("2026-12-01 12:00:00", "2026-12-11 12:00:00"),
              ("ship_tracking", "WMWHSE2"): ("2026-12-09 12:00:00", "2026-12-11 12:00:00"),
              ("receipt_putaway", "WMWHSE2"): ("2026-12-06 12:00:00", "2026-12-11 12:00:00"),
          }, got_end)
    _, by_start = sync_tasks(now="2026-12-11 06:00:00", query_codes=["ship_tracking"],
                             warehouse_codes=["WMWHSE1", "WMWHSE2"], window_start="2026-12-10 03:00:00")
    check("run_sync 仅显式 start：各任务 start 原样、end=now",
          len(by_start) == 2
          and {(v["window_start"], v["window_end"]) for v in by_start.values()}
          == {("2026-12-10 03:00:00", "2026-12-11 06:00:00")},
          {k: (v["window_start"], v["window_end"]) for k, v in by_start.items()})
    _, by_both = sync_tasks(now=fixed_now, query_codes=["ship_tracking", "receipt_putaway"],
                            warehouse_codes=["WMWHSE1", "WMWHSE2"],
                            window_start="2026-12-10 00:00:00", window_end="2026-12-11 00:00:00")
    check("run_sync 显式 start+end：所有选中任务原样使用",
          len(by_both) == 4
          and {(v["window_start"], v["window_end"]) for v in by_both.values()}
          == {("2026-12-10 00:00:00", "2026-12-11 00:00:00")},
          {k: (v["window_start"], v["window_end"]) for k, v in by_both.items()})

    print("== run_sync 并发 workers ==")
    active = {"now": 0, "max": 0}
    active_lock = threading.Lock()
    orig_run_task = runner.run_task

    def _fake_concurrent_task(*args, **kwargs):
        query, warehouse = args[0], args[1]
        with active_lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        try:
            time.sleep(0.12)
            return {
                "query_code": query["manifest"]["code"],
                "warehouse_code": warehouse["code"],
                "status": "dry-run-ok",
            }
        finally:
            with active_lock:
                active["now"] -= 1

    try:
        runner.run_task = _fake_concurrent_task
        res_workers = runner.run_sync(
            dry_run=True, workers=2, logger=wlogger,
            query_codes=["ship_tracking"],
            warehouse_codes=["WMWHSE1", "WMWHSE2", "WMWHSE3", "WMWHSE4"],
        )
    finally:
        runner.run_task = orig_run_task
    worker_order = [(t["query_code"], t["warehouse_code"]) for t in res_workers["tasks"]]
    check("workers=2 实际并发执行且结果保持 tasks 原顺序",
          active["max"] == 2
          and worker_order == [
              ("ship_tracking", "WMWHSE1"), ("ship_tracking", "WMWHSE2"),
              ("ship_tracking", "WMWHSE3"), ("ship_tracking", "WMWHSE4"),
          ]
          and res_workers["summary"] == {"tasks": 4, "ok": 4, "failed": 0},
          (active, worker_order, res_workers["summary"]))
    for bad_workers in (0, 5, True, "2"):
        try:
            runner.run_sync(dry_run=True, workers=bad_workers, logger=wlogger,
                            query_codes=["ship_tracking"], warehouse_codes=["WMWHSE1"])
            check("workers 非法值被拒绝：%r" % (bad_workers,), False)
        except runner.RunnerError as exc:
            check("workers 非法值被拒绝：%r" % (bad_workers,), "workers 必须是 1-4" in str(exc), str(exc))
    for explicit_empty in ("window_start", "window_end"):
        try:
            runner.resolve_window(ship["manifest"], now=NOW, warehouse=wy["WMWHSE2"],
                                  **{explicit_empty: ""})
            check("显式空字符串窗口不被当作未传：" + explicit_empty, False)
        except (runner.RunnerError, registry.RegistryError):
            check("显式空字符串窗口不被当作未传：" + explicit_empty, True)

    print("== 规范化 ==")
    ship_m = ship["manifest"]
    cmap = registry.raw_columns_for(ship_m)
    raw = {}
    for col in ship_m["columns"]:
        if col in ship_m["numeric_columns"]:
            raw[cmap[col]] = "12.50"
        else:
            raw[cmap[col]] = "值-" + col
    raw[cmap["订单数量"]] = " 12.50 "
    raw[cmap["拣货数量"]] = "0"
    raw[cmap["出库数量"]] = 3
    raw[cmap["金额"]] = None
    rows = normalize.normalize_rows([raw], ship_m)
    row = rows[0]
    check("输出列顺序与列数", list(row.keys()) == ship_m["columns"] and len(row) == 39)
    check("数值规范化", row["订单数量"] == "12.5" and row["拣货数量"] == "0" and row["出库数量"] == "3" and row["金额"] is None, (row["订单数量"], row["拣货数量"], row["出库数量"], row["金额"]))
    check("大小写重命名", row["wms单号"] == "值-wms单号" and "WMS单号" not in row)
    raw_missing = dict(raw)
    raw_missing.pop(cmap["金额"])
    try:
        normalize.normalize_rows([raw_missing], ship_m)
        check("缺列报错", False)
    except normalize.NormalizeError as exc:
        check("缺列报错", "缺少列" in str(exc), str(exc))
    raw_extra = dict(raw, 额外列="x")
    try:
        normalize.normalize_rows([raw_extra], ship_m)
        check("多列报错", False)
    except normalize.NormalizeError as exc:
        check("多列报错", "多余列" in str(exc), str(exc))
    for bad, label in (("abc", "非数值"), ("NaN", "NaN"), ("Infinity", "Infinity")):
        raw_bad = dict(raw)
        raw_bad[cmap["订单数量"]] = bad
        try:
            normalize.normalize_rows([raw_bad], ship_m)
            check("数值非法拒绝：" + label, False)
        except normalize.NormalizeError:
            check("数值非法拒绝：" + label, True)
    small = dict(ship_m, max_rows=1)
    try:
        normalize.normalize_rows([raw, raw], small)
        check("超 max_rows 拒绝截断", False)
    except normalize.NormalizeError:
        check("超 max_rows 拒绝截断", True)
    inb_m = inb["manifest"]
    icmap = registry.raw_columns_for(inb_m)
    iraw = {icmap[c]: "x" for c in inb_m["columns"]}
    iraw[icmap["lpn"]] = " "
    iraw[icmap["收货量"]] = "2"
    iraw[icmap["上架量"]] = None
    irows = normalize.normalize_rows([iraw], inb_m)
    check("收货 LPN 单空格保留", irows[0]["lpn"] == " " and irows[0]["收货量"] == "2" and irows[0]["上架量"] is None, irows[0]["lpn"])
    check("收货别名大小写映射", "ERP仓库名称" not in irows[0] and irows[0]["erp仓库名称"] == "x")

    print("== 重试 / 熔断 ==")
    sleeps = []
    policy = RetryPolicy(attempts=3, base_delay=1.0, max_delay=4.0, sleep_fn=sleeps.append)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientRemoteError("temporary 503")
        return "ok"

    br = CircuitBreaker(threshold=3, cooldown_seconds=60.0, clock=lambda: 0.0)
    check("瞬时错误重试后成功", call_with_retry(flaky, policy, br) == "ok")
    check("重试次数与退避", calls["n"] == 3 and sleeps == [1.0, 2.0], (calls["n"], sleeps))
    check("成功后熔断清零", br.consecutive_failures == 0 and not br.is_open())
    fatal_calls = {"n": 0}

    def fatal_fn():
        fatal_calls["n"] += 1
        raise FatalRemoteError("syntax error")

    try:
        call_with_retry(fatal_fn, policy, br)
        check("Fatal 直接抛", False)
    except FatalRemoteError:
        check("Fatal 直接抛", True)
    check("Fatal 不重试不增加熔断计数", fatal_calls["n"] == 1 and br.consecutive_failures == 0)
    br2 = CircuitBreaker(threshold=2, cooldown_seconds=10.0, clock=lambda: 0.0)
    n_all = {"n": 0}

    def always_transient():
        n_all["n"] += 1
        raise TransientRemoteError("timed out")

    try:
        call_with_retry(always_transient, RetryPolicy(attempts=2, base_delay=0, sleep_fn=lambda s: None), br2)
        check("连续瞬时错误最终上抛", False)
    except TransientRemoteError as exc:
        check("连续瞬时错误最终上抛并标明次数", "已重试 2 次" in str(exc), str(exc))
    check("熔断计数与打开", n_all["n"] == 2 and br2.consecutive_failures == 2 and br2.is_open())
    try:
        call_with_retry(always_transient, RetryPolicy(attempts=2, base_delay=0), br2)
        check("熔断打开后快速失败", False)
    except TransientRemoteError:
        check("熔断打开后不调用远端", n_all["n"] == 2)
    time.sleep(0)  # 仅占位；下面用假时钟验证冷却
    clk = {"t": 0.0}
    br3 = CircuitBreaker(threshold=1, cooldown_seconds=5.0, clock=lambda: clk["t"])
    fn_fail = {"fail": True, "n": 0}

    def probe():
        fn_fail["n"] += 1
        if fn_fail["fail"]:
            raise TransientRemoteError("timed out")
        return "recovered"

    try:
        call_with_retry(probe, RetryPolicy(attempts=1, base_delay=0), br3)
    except TransientRemoteError:
        pass
    check("阈值1失败后打开", br3.is_open())
    clk["t"] = 5.0
    fn_fail["fail"] = False
    check("冷却后放行探测并恢复", call_with_retry(probe, RetryPolicy(attempts=1, base_delay=0), br3) == "recovered" and not br3.is_open())
    check("错误分级", resilience.classify_remote_error("CLIENT_HTTP_NOT_IMPLEMENTED") is FatalRemoteError
          and resilience.classify_remote_error("HTTP 503 Service Unavailable") is TransientRemoteError
          and resilience.classify_remote_error("[CODE:-2106] 无效的表或视图名[SO]") is FatalRemoteError
          and resilience.classify_remote_error("timed out") is TransientRemoteError)

    print("== 日志脱敏 ==")
    rec = logging.LogRecord("dm_sync", logging.INFO, __file__, 1,
                            "Authorization: Bearer secret123 dck_abcdef token=abc X-DM-Token: zzz", (), None)
    ok = logging_util.RedactingFilter().filter(rec)
    msg = rec.getMessage()
    check("日志脱敏生效", ok and "secret123" not in msg and "dck_abcdef" not in msg and "=abc" not in msg and "zzz" not in msg, msg)

    print("== 令牌加载 ==")
    tmp = tempfile.mkdtemp(prefix="dm_sync_token_")
    old_env_mcp = os.environ.get("MCP_DATADRIVE_TOKEN")
    old_env_cloud = os.environ.get("DM_SYNC_TOKEN")
    try:
        cred = os.path.join(tmp, ".credentials.yaml")
        with open(cred, "w", encoding="utf-8") as fh:
            fh.write('MCP_DATADRIVE_TOKEN: "file-mcp-token"\nDM_SYNC_TOKEN: file-cloud-token\n')
        os.environ.pop("MCP_DATADRIVE_TOKEN", None)
        os.environ.pop("DM_SYNC_TOKEN", None)
        tok, src = mcp_client.load_mcp_token(env_name="MCP_DATADRIVE_TOKEN", credentials_file=cred)
        check("MCP 令牌读 credentials 文件", tok == "file-mcp-token" and src == "credentials", (tok, src))
        os.environ["MCP_DATADRIVE_TOKEN"] = "env-token"
        tok, src = mcp_client.load_mcp_token(env_name="MCP_DATADRIVE_TOKEN", credentials_file=cred)
        check("MCP 环境变量优先于文件", tok == "env-token" and src == "environment")
        tok, src = mcp_client.load_mcp_token("explicit", "MCP_DATADRIVE_TOKEN", cred)
        check("MCP 显式参数优先", tok == "explicit" and src == "explicit")
        ctok, csrc = cloud_client.load_cloud_token(env_name="DM_SYNC_TOKEN", credentials_file=cred)
        check("云令牌读 credentials 文件", ctok == "file-cloud-token" and csrc == "credentials")
        try:
            mcp_client.load_mcp_token(env_name="MCP_MISSING_TOKEN", credentials_file=cred)
            check("缺令牌报错", False)
        except FatalRemoteError:
            check("缺令牌报错", True)
    finally:
        if old_env_mcp is None:
            os.environ.pop("MCP_DATADRIVE_TOKEN", None)
        else:
            os.environ["MCP_DATADRIVE_TOKEN"] = old_env_mcp
        if old_env_cloud is None:
            os.environ.pop("DM_SYNC_TOKEN", None)
        else:
            os.environ["DM_SYNC_TOKEN"] = old_env_cloud
        shutil.rmtree(tmp, ignore_errors=True)

    print("== MCP HTTP 客户端 ==")
    mcp_state = {"calls": []}

    class McpHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            mcp_state["calls"].append({
                "method": payload.get("method"),
                "id": payload.get("id"),
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "payload": payload,
            })
            method = payload.get("method")
            if method == "initialize":
                body = {"jsonrpc": "2.0", "id": payload["id"], "result": {
                    "protocolVersion": "2025-06-18", "serverInfo": {"name": "fake-mcp", "version": "1.0"}}}
                data = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-123")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            sql = payload["params"]["arguments"].get("sql", "")
            if "FAIL_TRANSIENT" in sql:
                result = {"isError": True, "content": [{"type": "text", "text": "HTTP 503 Service Unavailable"}]}
            elif "FAIL_FATAL" in sql:
                result = {"isError": True, "content": [{"type": "text", "text": "[CODE:-2106] 无效的表或视图名[SO]"}]}
            elif "PAGE_TEST" in sql:
                page_match = re.search(r"OFFSET (\d+) ROWS FETCH NEXT (\d+) ROWS ONLY", sql)
                offset = int(page_match.group(1)) if page_match else 0
                limit = int(payload["params"]["arguments"].get("max_rows") or 10)
                all_page_rows = [{"a": str(i)} for i in range(5)]
                page_rows = all_page_rows[offset:offset + limit]
                result = {"structuredContent": {
                    "columns": ["a"], "rows": page_rows, "row_count": len(page_rows),
                }, "content": []}
            else:
                result = {"structuredContent": {"columns": ["a"], "rows": [{"a": "1"}]}, "content": []}
            blob = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result}, ensure_ascii=False)
            data = ("event: message\ndata: " + blob + "\n\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), McpHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = mcp_client.StreamableHttpMcpClient(url="http://127.0.0.1:%d/mcp" % port, token="test-token", timeout=5)
        info = client.initialize()
        check("MCP initialize 返回 serverInfo", info.get("name") == "fake-mcp", info)
        check("MCP 保存 session header", client.session_id == "sess-123", client.session_id)
        check("MCP 发 initialized 通知", [c["method"] for c in mcp_state["calls"]][:2] == ["initialize", "notifications/initialized"])
        rows = client.query_direct("SELECT 1 AS a FROM DUAL", 5, 10)
        check("MCP query_direct 解 SSE structuredContent", rows == [{"a": "1"}], rows)
        last = mcp_state["calls"][-1]
        check("MCP 请求带 Bearer 与 session", last["headers"].get("authorization") == "Bearer test-token"
              and last["headers"].get("mcp-session-id") == "sess-123")
        try:
            client.query_direct("SELECT 'FAIL_TRANSIENT' FROM DUAL", 5, 10)
            check("MCP isError 瞬时→Transient", False)
        except TransientRemoteError:
            check("MCP isError 瞬时→Transient", True)
        try:
            client.query_direct("SELECT 'FAIL_FATAL' FROM DUAL", 5, 10)
            check("MCP isError 语法→Fatal", False)
        except FatalRemoteError:
            check("MCP isError 语法→Fatal", True)
        old_page_size = mcp_client.DATADRIVE_PAGE_SIZE
        mcp_client.DATADRIVE_PAGE_SIZE = 2
        try:
            before_page = len(mcp_state["calls"])
            page_rows = client.query_direct("SELECT 'PAGE_TEST' AS a FROM DUAL ORDER BY 1", 5, 10)
            page_calls = mcp_state["calls"][before_page:]
            check("MCP query_direct 超过单页上限时自动分页取全",
                  [r["a"] for r in page_rows] == ["0", "1", "2", "3", "4"], page_rows)
            offsets = []
            for call in page_calls:
                sql_text = call["payload"]["params"]["arguments"]["sql"]
                match = re.search(r"OFFSET (\d+) ROWS FETCH NEXT (\d+) ROWS ONLY", sql_text)
                offsets.append(match.groups() if match else None)
            check("MCP 分页 OFFSET/FETCH 参数正确",
                  offsets == [("0", "2"), ("2", "2"), ("4", "2")]
                  and all(c["payload"]["params"]["arguments"]["max_rows"] == 2 for c in page_calls), offsets)
            try:
                client.query_direct("SELECT 'PAGE_TEST' AS a FROM DUAL ORDER BY 1", 5, 3)
                check("MCP query_direct 超 max_rows 中止而不静默截断", False)
            except FatalRemoteError as exc:
                check("MCP query_direct 超 max_rows 中止而不静默截断",
                      "超过 manifest.max_rows" in str(exc), str(exc))
        finally:
            mcp_client.DATADRIVE_PAGE_SIZE = old_page_size
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    try:
        mcp_client.StreamableHttpMcpClient.unwrap_table({"result": json.dumps({"columns": ["a"], "rows": [{"a": 1}]})})
        check("MCP unwrap_table 兼容内层 JSON", True)
    except Exception as exc:  # noqa: BLE001
        check("MCP unwrap_table 兼容内层 JSON", False, str(exc))
    try:
        mcp_client.StreamableHttpMcpClient.unwrap_table({"bad": 1})
        check("MCP unwrap_table 拒绝异常结构", False)
    except mcp_client.McpClientError:
        check("MCP unwrap_table 拒绝异常结构", True)

    print("== 云 HTTP 客户端 ==")
    cloud_state = {"calls": []}

    class CloudHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _write(self, code, obj=None, raw=None):
            data = (raw if raw is not None else json.dumps(obj, ensure_ascii=False)).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            cloud_state["calls"].append((self.path, payload, self.headers.get("X-DM-Token")))
            if self.headers.get("X-DM-Token") != "cloud-token":
                self._write(401, {"error": "bad token"})
                return
            if payload.get("conflict"):
                self._write(409, {"error": "run_id 已存在且创建参数不同"})
                return
            if payload.get("transient"):
                self._write(503, {"error": "busy"})
                return
            self._write(200, {"ok": True, "echo": payload})

        def do_GET(self):
            if self.headers.get("X-DM-Token") != "cloud-token":
                self._write(401, {"error": "bad token"})
                return
            self._write(200, {"batches": [], "states": []})

    cserver = ThreadingHTTPServer(("127.0.0.1", 0), CloudHandler)
    cport = cserver.server_address[1]
    cthread = threading.Thread(target=cserver.serve_forever, daemon=True)
    cthread.start()
    try:
        cc = cloud_client.CloudClient(base_url="http://127.0.0.1:%d" % cport, token="cloud-token", timeout=5)
        got = cc.create_batch({"run_id": "dm-12345678", "transient": False})
        check("云客户端 create_batch", got.get("ok") is True and cloud_state["calls"][-1][0] == "/api/dm-sync/batches")
        cc.add_chunk("dm-12345678", {"chunk_index": 0, "row_start": 0, "rows": [{"a": "1"}]})
        check("云客户端 add_chunk 路径", cloud_state["calls"][-1][0] == "/api/dm-sync/batches/dm-12345678/chunks")
        cc.finalize("dm-12345678", {"row_count": 1})
        check("云客户端 finalize 路径", cloud_state["calls"][-1][0] == "/api/dm-sync/batches/dm-12345678/finalize")
        cc.report_failure({"query_code": "x", "warehouse_code": "y", "error": "boom"})
        check("云客户端 report_failure 路径", cloud_state["calls"][-1][0] == "/api/dm-sync/failures")
        check("云客户端 GET 列表", cc.list_batches(limit=10)["batches"] == [])
        try:
            cc.create_batch({"conflict": True})
            check("云 409→Fatal", False)
        except cloud_client.CloudClientError:
            check("云 409→Fatal", True)
        try:
            cc.create_batch({"transient": True})
            check("云 503→Transient", False)
        except TransientRemoteError:
            check("云 503→Transient", True)
        bad = cloud_client.CloudClient(base_url="http://127.0.0.1:%d" % cport, token="wrong-token", timeout=5)
        try:
            bad.create_batch({"x": 1})
            check("云 401→Fatal", False)
        except cloud_client.CloudClientError:
            check("云 401→Fatal", True)
    finally:
        cserver.shutdown()
        cserver.server_close()
        cthread.join(timeout=3)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
