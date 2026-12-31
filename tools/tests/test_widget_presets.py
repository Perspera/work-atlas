# -*- coding: utf-8 -*-
"""组件模板库结构测试：key 唯一，类型/数据源/维度/指标合法，常用模板齐全。

用法：
    python tools/tests/test_widget_presets.py
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.domain import widgets  # noqa: E402

FAILS = []
TYPES = {"kpi", "bar", "line", "pie", "funnel", "table", "detail", "alert", "progress", "text", "cards"}

# 本轮补齐的模板：默认页面里已经在用、但模板库此前没有。
NEW_KEYS = {
    "funnel-progress",
    "pie-ship-status",
    "pie-zone-share",
    "progress-route-check",
    "alert-overdue-unchecked",
    "kpi-labor-pick-people",
    "kpi-labor-check-people",
    "kpi-labor-receive-people",
    "kpi-labor-putaway-people",
    "table-labor-person",
    "bar-wave-rows",
    "bar-carrier-rows",
    "table-erp-summary",
    "kpi-erp-failed",
    "bar-labor-summary-person-pick",
    "bar-labor-summary-person-check",
    "table-labor-summary-person",
}


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    keys = [item.get("key") for item in widgets.PRESETS]
    check("模板 key 唯一", len(keys) == len(set(keys)), str([k for k in keys if keys.count(k) > 1]))
    check("模板 key 非空", all(keys), str(keys))

    bad = []
    for item in widgets.PRESETS:
        key = item.get("key")
        title = item.get("title") or ""
        desc = item.get("desc") or ""
        group = item.get("group") or ""
        kind = item.get("type")
        spec = item.get("spec") or {}
        ds = spec.get("dataset")
        w, h = item.get("w"), item.get("h")

        if not (title and desc and group and isinstance(spec, dict)):
            bad.append("%s 缺标题/说明/分组/spec" % key)
            continue
        if kind not in TYPES:
            bad.append("%s 类型未知 %s" % (key, kind))
            continue
        if not (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0):
            bad.append("%s 尺寸非法 %sx%s" % (key, w, h))
            continue
        # 漏斗是固定四段，不依赖数据源配置。
        if kind == "funnel":
            continue
        if ds not in widgets.DATASETS:
            bad.append("%s 数据源未知 %s" % (key, ds))
            continue
        supports = (widgets.DATASET_UI.get(ds) or {}).get("supports") or []
        if kind not in supports:
            bad.append("%s 数据源 %s 不支持 %s" % (key, ds, kind))
        dim = spec.get("dimension") or ""
        dims = (widgets.DATASETS.get(ds) or {}).get("dims") or []
        if dim and dim not in dims:
            bad.append("%s 维度未知 %s" % (key, dim))
        metrics = spec.get("metrics") or []
        allowed = widgets.DATASET_METRICS.get(ds) or []
        for metric in metrics:
            if metric not in allowed and metric not in widgets.METRIC_META:
                bad.append("%s 指标未知 %s" % (key, metric))

    check("所有模板结构合法", not bad, "；".join(bad[:5]))

    missing = sorted(NEW_KEYS - set(keys))
    check("本轮补齐的模板都在库中", not missing, str(missing))

    person_presets = [
        item for item in widgets.PRESETS
        if (item.get("spec") or {}).get("dataset") == "labor_summary_person"
    ]
    check("人员工作量汇总模板 >= 3", len(person_presets) >= 3,
          str([item.get("key") for item in person_presets]))

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
