# -*- coding: utf-8 -*-
"""人工作业量：一人一组名单 / 双角色两种作业 / 周月季汇总 / 金额。

在临时库副本上运行，不影响工作区 data/dashboard.db。
"""
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402


FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    real_db = os.path.join(BASE, "data", "dashboard.db")
    tmp_path = os.path.join(scratch, "test_labor_groups_%s.db" % os.getpid())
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
    from backend.domain import rules, widgets  # noqa: E402

    try:
        has_table = conn.execute(
            "SELECT COUNT(*) AS c FROM sqlite_master WHERE type='table' AND name='labor_group_members'"
        ).fetchone()["c"]
        check("人员分组表已创建", has_table == 1, str(has_table))

        date_row = conn.execute(
            "SELECT MAX(substr(pick_time,1,10)) AS d FROM ship_lines "
            "WHERE pick_time <> '' AND pick_person IS NOT NULL AND pick_person <> ''"
        ).fetchone()
        work_date = date_row["d"] if date_row and date_row["d"] else db.today_str()
        raw_stats = rules.labor_stats(conn, work_date, apply_roster=False)
        candidates = rules.labor_person_candidates(conn)
        pick_person = next(
            (row["person"] for row in raw_stats["rows"]
             if row["pick_rows"] > 0 and not row["check_rows"]), None
        )
        check_person = next(
            (row["person"] for row in raw_stats["rows"]
             if row["check_rows"] > 0 and row["pick_rows"] > 0), None
        )
        if not check_person:
            check_person = next(
                (row["person"] for row in raw_stats["rows"] if row["check_rows"] > 0), None
            )
        if not pick_person:
            pick_person = next(
                (c["person"] for c in candidates if c["pick_rows"] >= 10 and not c["check_rows"]), None
            )
        if pick_person == check_person and check_person:
            check_person = next(
                (row["person"] for row in raw_stats["rows"]
                 if row["check_rows"] > 0 and row["person"] != pick_person), None
            )
        check("找到测试人员（单拣 + 双角色/复核，且当天有作业）", bool(pick_person and check_person),
              "%s / %s" % (pick_person, check_person))

        counts = rules.labor_roster_update(
            conn, {"pick": [pick_person], "check": [check_person]}, 1
        )
        check("名单保存（一人一组）",
              counts.get("pick") == 1 and counts.get("check") == 1
              and counts.get("receive", 0) == 0 and counts.get("flexible", 0) == 0,
              str(counts))
        try:
            rules.labor_roster_update(conn, {"pick": [pick_person], "check": [pick_person]}, 1)
            check("同一人不能同时归两组", False, "未报错")
        except ValueError:
            check("同一人不能同时归两组", True)

        stats = rules.labor_stats(conn, work_date)
        names = {row["person"] for row in stats["rows"]}
        check("只统计名单内人员（当日）", names and names <= {pick_person, check_person},
              str(sorted(names)))
        groups = {row["person"]: row["group"] for row in stats["rows"]}
        check("人员行带分组", groups.get(pick_person) == "pick" and groups.get(check_person) == "check",
              str(groups))
        if check_person:
            row = next((item for item in stats["rows"] if item["person"] == check_person), None)
            check("双角色人员两种作业都保留",
                  row is not None and row["check_rows"] > 0 and row["pick_rows"] >= 0,
                  str(row and (row["check_rows"], row["pick_rows"])))
            check("人员金额字段可用",
                  row is not None and isinstance(row.get("check_amount"), (int, float)),
                  str(row and row.get("check_amount")))
        check("名单外人员计入 ungrouped", stats["ungrouped"]["people"] > 0,
              str(stats["ungrouped"]))
        check("当日合计 = 人员行之和",
              stats["totals"]["rows"] == sum(item["rows"] for item in stats["rows"]),
              "%s vs %s" % (stats["totals"]["rows"], sum(item["rows"] for item in stats["rows"])))
        check("小时组指标存在",
              all("group_pick_rows" in h and "group_check_rows" in h for h in stats["hourly"]),
              str(stats["hourly"][:1]))

        summary = rules.labor_summary(conn, work_date, "week", 0, None, True)
        check("汇总按名单返回两组",
              summary["configured"] and summary["groups"]["pick"]["rows"] >= 0
              and summary["groups"]["check"]["rows"] >= 0, str(summary.get("groups")))
        check("汇总合计 = 两组相加",
              summary["totals"]["rows"] == summary["groups"]["pick"]["rows"] + summary["groups"]["check"]["rows"],
              "%s vs %s" % (summary["totals"]["rows"],
                            summary["groups"]["pick"]["rows"] + summary["groups"]["check"]["rows"]))
        check("汇总含三周期 / 每日 / 人员",
              len(summary["strip"]) == 3 and len(summary["daily"]) >= 1 and len(summary["people"]) >= 1,
              "%s / %s / %s" % (len(summary["strip"]), len(summary["daily"]), len(summary["people"])))
        check("汇总含金额（元）", isinstance(summary["groups"]["check"]["amount"], (int, float))
              and summary["groups"]["check"]["amount"] > 0,
              str(summary["groups"]["check"]["amount"]))

        start = summary["range"]["start"]
        end = summary["range"]["clipped_end"]
        from datetime import date, datetime, timedelta  # noqa: E402

        d0 = datetime.strptime(start, "%Y-%m-%d").date()
        d1 = datetime.strptime(end, "%Y-%m-%d").date()
        daily_rows = 0
        daily_hours = 0.0
        daily_amount = 0.0
        day = d0
        while day <= d1:
            item = rules.labor_stats(conn, day.isoformat())
            daily_rows += item["totals"]["rows"]
            daily_hours += item["totals"].get("hours_total", 0.0)
            daily_amount += item["totals"]["amount"]
            day += timedelta(days=1)
        check("汇总行数 = 逐日名单口径之和", summary["totals"]["rows"] == daily_rows,
              "%s vs %s" % (summary["totals"]["rows"], daily_rows))
        check("汇总工时 = 逐日名单口径之和", abs(summary["totals"]["hours"] - daily_hours) <= 0.05,
              "%s vs %s" % (summary["totals"]["hours"], daily_hours))
        check("汇总金额 = 逐日名单口径之和（万元）",
              abs(summary["totals"]["amount"] - daily_amount) <= 0.05,
              "%s vs %s" % (round(summary["totals"]["amount"], 2), round(daily_amount, 2)))

        prev = rules.previous_labor_date(conn, work_date)
        check("上一作业日可取", bool(prev) and prev < work_date, "%s < %s" % (prev, work_date))

        arc_filtered = rules.labor_archive_stats(conn, work_date)
        arc_raw = rules.labor_archive_stats(conn, work_date, apply_roster=False)
        check("归档原始查看仍为全量",
              arc_raw["totals"]["rows"] >= arc_filtered["totals"]["rows"],
              "%s vs %s" % (arc_raw["totals"]["rows"], arc_filtered["totals"]["rows"]))

        spec = widgets.normalize_spec(
            {"dataset": "labor", "dimension": "person",
             "metrics": ["pick_rows", "check_rows"], "stacked": True}
        )
        check("堆叠参数被保留", spec.get("stacked") is True, str(spec))

        no_amount = rules.labor_summary(conn, work_date, "week", 0, None, False)
        check("无金额权限时金额置空", no_amount["with_amount"] is False
              and no_amount["groups"]["pick"]["amount"] is None,
              str(no_amount["groups"]["pick"].get("amount")))

        rules.labor_roster_update(conn, {"pick": [], "check": []}, 1)
        empty = rules.labor_summary(conn, work_date, "week", 0, None, True)
        check("名单未配置时汇总返回空态", empty.get("configured") is False, str(empty))
        check("名单未配置时实时页按全量统计",
              len(rules.labor_stats(conn, work_date)["rows"]) >= len(names),
              str(len(rules.labor_stats(conn, work_date)["rows"])))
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
