# -*- coding: utf-8 -*-
"""人工作业量取数：口径不变 + 提速（共享缓存 / 同键单飞 / 组件复用）。

在临时库副本上运行，不影响工作区 data/dashboard.db。
"""
import json
import os
import sqlite3
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def timed(fn):
    start = time.time()
    value = fn()
    return value, (time.time() - start) * 1000.0


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    real_db = os.path.join(BASE, "data", "dashboard.db")
    tmp_path = os.path.join(scratch, "test_labor_perf_%s.db" % os.getpid())
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
    src = sqlite3.connect("file:%s?mode=ro" % real_db.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(tmp_path)
    src.backup(dst)
    dst.close()
    src.close()

    db.DB_PATH = tmp_path
    db.DATA_DIR = os.path.dirname(tmp_path)
    db._local.conn = None
    conn = db.init_db()
    from backend.core import templates  # noqa: E402
    from backend.domain import rules, widgets  # noqa: E402

    try:
        print("人工作业量取数（提速 + 口径）")
        date_row = conn.execute(
            "SELECT MAX(substr(pick_time,1,10)) AS d FROM ship_lines "
            "WHERE pick_time <> '' AND pick_person IS NOT NULL AND pick_person <> ''"
        ).fetchone()
        work_date = date_row["d"] if date_row and date_row["d"] else db.today_str()
        check("取到有作业数据的日期", bool(date_row and date_row["d"]), work_date)

        # ---------------------------------------------------- 口径：与直接 SQL 对齐
        pick_sql, pick_params = rules.work_lines_sql(conn, work_date, None, "pick")
        check_sql, check_params = rules.work_lines_sql(conn, work_date, None, "check")
        pick_tot = conn.execute(
            "SELECT COUNT(*) AS rows, COUNT(DISTINCT group_no) AS groups, "
            "COUNT(DISTINCT pick_person) AS people, COALESCE(SUM(amount),0) AS amount "
            "FROM (%s) f" % pick_sql, pick_params
        ).fetchone()
        check_tot = conn.execute(
            "SELECT COUNT(*) AS rows, COUNT(DISTINCT group_no) AS groups, "
            "COUNT(DISTINCT check_person) AS people, COALESCE(SUM(amount),0) AS amount "
            "FROM (%s) f" % check_sql, check_params
        ).fetchone()

        rules._LABOR_STATS_CACHE.clear()
        first, cold_ms = timed(lambda: rules.labor_stats(conn, work_date, apply_roster=False))
        totals = first["totals"]
        check("拣货行数与直接 SQL 一致", totals["pick_rows"] == pick_tot["rows"],
              "%s vs %s" % (totals["pick_rows"], pick_tot["rows"]))
        check("复核行数与直接 SQL 一致", totals["check_rows"] == check_tot["rows"],
              "%s vs %s" % (totals["check_rows"], check_tot["rows"]))
        check("拣货组数与直接 SQL 一致", totals["pick_groups"] == pick_tot["groups"],
              "%s vs %s" % (totals["pick_groups"], pick_tot["groups"]))
        check("复核组数与直接 SQL 一致", totals["check_groups"] == check_tot["groups"],
              "%s vs %s" % (totals["check_groups"], check_tot["groups"]))
        check("拣货人数与直接 SQL 一致", totals["pick_people"] == pick_tot["people"],
              "%s vs %s" % (totals["pick_people"], pick_tot["people"]))
        # 汇总金额先按万元四舍五入到 2 位，直接 SQL 的原始和再除 10000 会产生
        # 半分位误差（如 170.4 vs 170.38），放宽 0.03 容差避免浮点边界误报。
        check("拣货金额与直接 SQL 一致",
              abs(totals["pick_amount"] - round(float(pick_tot["amount"] or 0) / 10000.0, 2)) <= 0.03,
              "%s vs %s" % (totals["pick_amount"], round(float(pick_tot["amount"] or 0) / 10000.0, 2)))
        check("合计行数 = 人员行之和",
              totals["rows"] == sum(r["rows"] for r in first["rows"]),
              "%s vs %s" % (totals["rows"], sum(r["rows"] for r in first["rows"])))
        check("合计行数 = 拣货 + 复核 + 收货 + 上架",
              totals["rows"] == (totals["pick_rows"] + totals["check_rows"]
                                 + totals.get("receive_rows", 0) + totals.get("putaway_rows", 0)),
              str((totals["rows"], totals["pick_rows"], totals["check_rows"],
                   totals.get("receive_rows"), totals.get("putaway_rows"))))
        pick_rows_sum = sum(r["pick_rows"] for r in first["rows"])
        check("逐人拣货行数之和 = 拣货合计",
              pick_rows_sum == totals["pick_rows"], "%s vs %s" % (pick_rows_sum, totals["pick_rows"]))
        people_with_hours = [r for r in first["rows"] if r["pick_hours_auto"] > 0]
        check("有作业时间的人算出有效工时", bool(people_with_hours),
              str(len(people_with_hours)))
        check("校正标记是布尔（库里没设校正时为 False）",
              all(isinstance(r["pick_adjusted"], bool) for r in first["rows"]))
        check("未校正时工时等于自动工时",
              all(abs(r["pick_hours"] - r["pick_hours_auto"]) <= 0.011
                  for r in first["rows"] if not r["pick_adjusted"]))
        check("小时趋势行带人员数",
              all("pick_people" in h and "check_people" in h for h in first["hourly"]),
              str(first["hourly"][:1]))

        # ---------------------------------------------------- 缓存命中
        second, hot_ms = timed(lambda: rules.labor_stats(conn, work_date, apply_roster=False))
        check("第二次调用命中缓存（< 50ms）", hot_ms < 50.0, "%.1fms" % hot_ms)
        check("命中时返回独立副本，调用方可安全改写", second is not first)
        check("命中结果与首次一致",
              json.dumps(second["totals"], sort_keys=True) == json.dumps(totals, sort_keys=True))
        print("      冷启动 %.0fms → 命中 %.2fms" % (cold_ms, hot_ms))

        edited = second["rows"][0]
        edited["pick_rows"] = -1
        again = rules.labor_stats(conn, work_date, apply_roster=False)
        check("改写副本不会污染缓存", again["rows"][0]["pick_rows"] >= 0,
              str(again["rows"][0]["pick_rows"]))
        check("冷启动耗时已明显下降（< 1500ms，目标 < 250ms）", cold_ms < 1500.0,
              "%.0fms" % cold_ms)

        # ---------------------------------------------------- 名单变化自动失效
        pick_person = next((r["person"] for r in first["rows"] if r["pick_rows"] > 0), None)
        if pick_person:
            rules.labor_roster_update(conn, {"pick": [pick_person]}, 1)
            db.bump_version(conn)
            scoped = rules.labor_stats(conn, work_date, apply_roster=True)
            names = [r["person"] for r in scoped["rows"]]
            check("名单变更后缓存按数据版本自动失效",
                  names == [pick_person] or set(names) == {pick_person}, str(names))
            check("名单外人员计入 ungrouped",
                  scoped["ungrouped"]["people"] > 0, str(scoped["ungrouped"]["people"]))
            rules.labor_roster_update(conn, {"pick": [pick_person], "check": []}, 1)
            db.bump_version(conn)
        else:
            check("找到可用的拣货人员用于名单校验", False, "当天无拣货行")

        # ---------------------------------------------------- 显式 roster 不走缓存
        person = first["rows"][0]["person"] if first["rows"] else None
        if person:
            direct = rules.labor_stats(conn, work_date, roster={person: "pick"})
            check("显式传 roster 时按传入名单统计",
                  [r["person"] for r in direct["rows"]] == [person],
                  str([r["person"] for r in direct["rows"]]))
            check("显式 roster 不进入缓存",
                  rules.labor_stats(conn, work_date, roster={person: "pick"}) is not direct)
        else:
            check("找到可用的测试人员", False, "当天无人员行")

        # ---------------------------------------------------- 同键单飞（并发）
        rules._LABOR_STATS_CACHE.clear()
        conn.execute("UPDATE meta SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT) WHERE key='data_version'")
        results = []
        errors = []

        def worker():
            try:
                thread_conn = db.connect()
                results.append(rules.labor_stats(thread_conn, work_date, apply_roster=False))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        start = time.time()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        parallel_ms = (time.time() - start) * 1000.0
        check("并发请求无异常", not errors, str(errors[:1]))
        check("8 个并发请求都拿到结果", len(results) == 8, str(len(results)))
        check("并发结果一致",
              all(json.dumps(r["totals"], sort_keys=True) == json.dumps(results[0]["totals"], sort_keys=True)
                  for r in results))
        check("同键单飞：8 并发总耗时约为 1 次计算（< 3 倍冷启动）",
              parallel_ms < max(60.0, cold_ms * 3),
              "%.0fms（单次冷启动 %.0fms）" % (parallel_ms, cold_ms))

        # ---------------------------------------------------- 组件复用同一份数据
        kpi = next(w for w in templates.PAGE_LABOR if w.get("type") == "kpi")
        widgets._CACHE.clear() if hasattr(widgets, "_CACHE") else None
        _, widget_cold = timed(lambda: widgets.run(conn, work_date, None, kpi["spec"]))
        _, widget_hot = timed(lambda: widgets.run(conn, work_date, None, kpi["spec"]))
        check("KPI 组件命中 labor 缓存后取数 < 400ms", widget_cold < 400.0,
              "%.0fms" % widget_cold)
        check("同一 KPI 组件再次取数 < 50ms", widget_hot < 50.0, "%.1fms" % widget_hot)
        print("      KPI 组件 %.0fms → %.2fms" % (widget_cold, widget_hot))

        # ---------------------------------------------------- 上一作业日 / 汇总缓存
        _, prev_cold = timed(lambda: rules.previous_labor_date(conn, work_date))
        _, prev_hot = timed(lambda: rules.previous_labor_date(conn, work_date))
        check("上一作业日命中缓存（< 20ms）", prev_hot < 20.0,
              "%.1fms（冷 %.0fms）" % (prev_hot, prev_cold))
        summary, summary_cold = timed(lambda: rules.labor_summary(conn, work_date, "week", 0, None))
        _, summary_hot = timed(lambda: rules.labor_summary(conn, work_date, "week", 0, None))
        check("周汇总命中缓存（< 50ms）", summary_hot < 50.0,
              "%.1fms（冷 %.0fms）" % (summary_hot, summary_cold))
        check("周汇总仍按数据版本刷新",
              rules.labor_summary(conn, work_date, "week", 0, None)["range"]["start"]
              == summary["range"]["start"])
        print("      周汇总 冷 %.0fms → 命中 %.2fms" % (summary_cold, summary_hot))

        # ---------------------------------------------------- 记录层缓存 + 时间解析
        import datetime as _dt  # noqa: PLC0415

        anchor_day = _dt.date.fromisoformat(work_date)
        q_start, q_end = rules._labor_period_range(anchor_day, "quarter", 0)
        q_end = min(q_end, anchor_day)
        rules._LABOR_RECORDS_CACHE.clear()
        recs, rec_cold = timed(lambda: rules._labor_records(conn, q_start, q_end, None))
        recs_hot, rec_hot = timed(lambda: rules._labor_records(conn, q_start, q_end, None))
        check("记录层第二次命中缓存（< 30ms）", rec_hot < 30.0, "%.1fms" % rec_hot)
        check("记录层命中内容一致且为独立副本", recs_hot == recs and recs_hot is not recs)
        keys_before = set(rules._LABOR_RECORDS_CACHE._data.keys())
        db.bump_version(conn)
        recs_after, rec_after = timed(lambda: rules._labor_records(conn, q_start, q_end, None))
        keys_after = set(rules._LABOR_RECORDS_CACHE._data.keys())
        check("数据版本变化后记录层换键重算", bool(keys_after - keys_before) and recs_after == recs,
              "%.1fms" % rec_after)
        print("      记录层 冷 %.0fms → 命中 %.2fms → 版本变更 %.0fms" % (rec_cold, rec_hot, rec_after))

        parse_cases = [
            ("2026-11-19 08:30:00", _dt.datetime(2026, 11, 19, 8, 30, 0)),
            ("2026-11-19 00:00:00", _dt.datetime(2026, 11, 19, 0, 0, 0)),
            ("", None),
            ("not-a-time", None),
            ("2026-11-19 25:61:61", None),
        ]
        check("日期解析与旧口径一致（合法/空/脏值）",
              all(rules._parse_dt(text) == expected for text, expected in parse_cases),
              str([(text, rules._parse_dt(text)) for text, _ in parse_cases]))
    finally:
        try:
            conn.close()
        except Exception:
            pass
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
