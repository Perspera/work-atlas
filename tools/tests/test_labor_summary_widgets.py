# -*- coding: utf-8 -*-
"""人工作业量汇总组件：周期上下文 / 分组筛选 / 人员分组 / 库区中文名。"""
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.core import templates  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    real_db = os.path.join(BASE, "data", "dashboard.db")
    tmp_path = os.path.join(scratch, "test_labor_summary_%s.db" % os.getpid())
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
        check("汇总页面模板存在",
              any(item["key"] == "labor_summary" for item in templates.PAGE_TEMPLATES))
        summary_tpl = next(item for item in templates.PAGE_TEMPLATES
                           if item["key"] == "labor_summary")
        ids = {w["id"] for w in summary_tpl["widgets"]}
        check("汇总默认布局含两组人员图",
              {"pg-ls-person-pick", "pg-ls-person-check"} <= ids, str(sorted(ids)))
        check("汇总默认布局含周期/每日/明细",
              {"pg-ls-period-rows", "pg-ls-period-amount", "pg-ls-daily-pick",
               "pg-ls-daily-check", "pg-ls-table"} <= ids, str(sorted(ids)))
        pick_widget = next(w for w in summary_tpl["widgets"] if w["id"] == "pg-ls-person-pick")
        check("拣货组人员图本组指标在前",
              pick_widget["spec"]["metrics"] == ["pick_rows", "check_rows"], str(pick_widget["spec"]))
        check("拣货组人员图带组筛选",
              (pick_widget["spec"].get("filter") or {}).get("group") == "pick", str(pick_widget["spec"]))

        raw = rules.labor_stats(conn, "2026-11-15", apply_roster=False)
        pick_person = next((r["person"] for r in raw["rows"]
                            if r["pick_rows"] > 0 and not r["check_rows"]), None)
        check_person = next((r["person"] for r in raw["rows"]
                             if r["check_rows"] > 0 and r["pick_rows"] > 0), None)
        rules.labor_roster_update(conn, {"pick": [pick_person], "check": [check_person]}, 1)
        db.bump_version(conn)

        ctx = {"period": "week", "offset": 0}
        value = widgets.single_value(conn, "2026-11-15", 1,
                                     {"dataset": "labor_summary", "metrics": ["pick_group_rows"]},
                                     True, False, ctx)
        check("汇总 KPI 可取值", isinstance(value.get("value"), (int, float)), str(value))
        prev = widgets.single_value(conn, "2026-11-15", 1,
                                    {"dataset": "labor_summary", "metrics": ["pick_group_rows"]},
                                    True, False, {"period": "week", "offset": -1})
        check("汇总 KPI 上期可取", prev.get("value") is not None, str(prev))

        period_data = widgets.run(conn, "2026-11-15", 1, {
            "dataset": "labor_summary_period", "dimension": "period",
            "metrics": ["pick_rows", "check_rows"], "limit": 3,
        }, True, False, ctx)
        check("周期柱图三个分类", period_data["categories"] == ["本周", "本月", "本季度"],
              str(period_data.get("categories")))
        check("周期柱图两序列", [s["metric"] for s in period_data["series"]] == ["pick_rows", "check_rows"],
              str(period_data.get("series")))

        daily = widgets.run(conn, "2026-11-15", 1, {
            "dataset": "labor_summary_daily", "dimension": "date",
            "metrics": ["pick_group_rows", "check_group_rows"], "limit": 31,
        }, True, False, ctx)
        check("每日折线有分类/序列", bool(daily["categories"]) and len(daily["series"]) == 2,
              str(daily.get("categories")))

        person_check = widgets.run(conn, "2026-11-15", 1, {
            "dataset": "labor_summary_person", "dimension": "person",
            "filter": {"group": "check"}, "metrics": ["check_rows", "pick_rows"],
            "limit": 10,
        }, True, False, ctx)
        check("汇总人员图只含复核组",
              all(str(item).startswith("复核组 · ") for item in person_check["categories"]),
              str(person_check["categories"]))
        check("汇总人员图序列按组内主作业优先",
              [s["metric"] for s in person_check["series"]] == ["check_rows", "pick_rows"],
              str(person_check["series"]))

        person_pick = widgets.run(conn, "2026-11-15", 1, {
            "dataset": "labor", "dimension": "person",
            "filter": {"group": "pick"}, "metrics": ["pick_rows", "check_rows"], "limit": 10,
        }, True, False, ctx)
        check("实时人员图 group 筛选生效",
              all(item == pick_person for item in person_pick["categories"]),
              str(person_pick["categories"]))

        conn.execute("INSERT OR REPLACE INTO zone_names(zone, display_name) VALUES('F','散件区')")
        conn.commit()
        db.bump_version(conn)
        zone_data = widgets.run(conn, "2026-11-15", 1, {
            "dataset": "lines", "dimension": "zone", "metrics": ["rows"], "limit": 8,
        }, True, False, ctx)
        check("库区组件显示中文名", "F 散件区" in zone_data["categories"],
              str(zone_data["categories"]))

        spec = widgets.normalize_spec({
            "dataset": "labor_summary_person", "dimension": "person",
            "filter": {"group": "check"}, "metrics": ["check_rows"], "limit": 5,
        })
        check("分组筛选保留", (spec.get("filter") or {}).get("group") == "check", str(spec))

        person_presets = [
            item for item in widgets.PRESETS
            if (item.get("spec") or {}).get("dataset") == "labor_summary_person"
        ]
        check("人员工作量汇总有可添加预设", len(person_presets) >= 3,
              str([item.get("key") for item in person_presets]))
        check("人员工作量预设含柱图与明细表",
              {"bar", "table"} <= {item.get("type") for item in person_presets},
              str([item.get("type") for item in person_presets]))
        check("人员工作量预设维度为 person",
              all((item.get("spec") or {}).get("dimension") == "person" for item in person_presets),
              str([(item.get("spec") or {}).get("dimension") for item in person_presets]))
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
