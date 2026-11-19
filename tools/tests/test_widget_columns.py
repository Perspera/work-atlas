# -*- coding: utf-8 -*-
"""组件表格列裁剪单元测试：fields / column_order / hidden_columns 的优先级。

用法：
    python tools/tests/test_widget_columns.py
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.domain import widgets  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _columns(*keys):
    return [{"key": key, "label": key.upper()} for key in keys]


def _keys(result):
    return [col.get("key") for col in result]


def main():
    columns = _columns("a", "b", "c", "d")

    # column_order 决定顺序，fields 作为白名单（即使 fields 自己顺序不同）。
    out = widgets._visible_columns(columns, {
        "fields": ["c", "a"], "column_order": ["a", "b", "c", "d"],
    })
    check("fields 白名单 + column_order 顺序", _keys(out) == ["a", "c"], _keys(out))

    # 只有 hidden_columns（旧布局形态）。
    out = widgets._visible_columns(columns, {"hidden_columns": ["b"]})
    check("仅 hidden_columns 时按原顺序剔除", _keys(out) == ["a", "c", "d"], _keys(out))

    # fields 与固定列完全对不上（alerts 的 label/metrics）时不能清空表格。
    out = widgets._visible_columns(columns, {
        "fields": ["label", "rows"], "column_order": ["a", "b", "c", "d"],
    })
    check("fields 与列不匹配时回退为原列", _keys(out) == ["a", "b", "c", "d"], _keys(out))

    # 显式允许与隐藏冲突时，隐藏优先。
    out = widgets._visible_columns(columns, {
        "fields": ["a", "c"], "hidden_columns": ["a"],
    })
    check("hidden_columns 优先于 fields", _keys(out) == ["c"], _keys(out))

    # 全部隐藏时返回空列，尊重用户配置。
    out = widgets._visible_columns(columns, {"hidden_columns": ["a", "b", "c", "d"]})
    check("全部隐藏时返回空列", out == [], out)

    # 空列/非法列不报错。
    check("空列返回空列表", widgets._visible_columns([], {"fields": ["a"]}) == [])
    check("非法列被忽略",
          _keys(widgets._visible_columns([{"key": ""}, {"label": "x"}], {})) == [])

    # battery 默认隐藏 address，并随裁剪真正消失。
    spec = widgets.normalize_spec({"dataset": "battery"})
    check("battery 默认隐藏 address",
          "address" in (spec.get("hidden_columns") or []), spec.get("hidden_columns"))
    battery_columns = _columns("order_date", "group_no", "dealer_short", "lines", "address")
    out = widgets._visible_columns(battery_columns, spec)
    check("battery 裁剪后不含 address",
          "address" not in _keys(out), _keys(out))
    check("battery 其余列保留原顺序",
          _keys(out) == ["order_date", "group_no", "dealer_short", "lines"], _keys(out))

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
