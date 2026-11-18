# -*- coding: utf-8 -*-
"""大屏配置：旧配置升级、字段收敛、保存校验、按页隐藏组件。

纯函数测试，不需要真实库；load() 用一个只有 meta 表的内存库。
"""
import json
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.domain import screen_config  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def meta_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
    return conn


def main():
    print("大屏配置（screen_config）")

    default = screen_config.normalize(None)
    check("空配置回退默认 5 页",
          [i["id"] for i in default["items"]] == list(screen_config.DEFAULT_ITEMS),
          str([i["id"] for i in default["items"]]))
    check("默认停留为空（跟全局间隔）、间隔 15s、刷新 60s",
          all(i["dwell"] is None for i in default["items"])
          and default["interval"] == 15 and default["refresh_seconds"] == 60,
          str((default["interval"], default["refresh_seconds"])))
    check("默认声音关闭", default["audio"]["mode"] == "off", default["audio"]["mode"])
    check("默认显示项全开",
          default["show_title"] and default["show_clock"] and default["show_banner"])
    check("版本号固定为 2", default["version"] == 2, str(default.get("version")))

    legacy = screen_config.normalize(
        {"items": ["overview", "labor"], "interval": 10, "sound": True}
    )
    check("旧配置字符串数组升级为对象数组",
          legacy["items"] == [
              {"id": "overview", "dwell": None, "hidden": [], "period": None, "offset": 0},
              {"id": "labor", "dwell": None, "hidden": [], "period": None, "offset": 0},
          ], str(legacy["items"]))
    check("旧 sound=true 升级为 beep", legacy["audio"]["mode"] == "beep",
          legacy["audio"]["mode"])
    check("旧 interval 保留", legacy["interval"] == 10, str(legacy["interval"]))
    check("旧 sound=false 升级为 off",
          screen_config.normalize({"items": ["labor"], "sound": False})["audio"]["mode"] == "off")

    clamped = screen_config.normalize(
        {"items": [{"id": "a", "dwell": 3}, {"id": "b", "dwell": 900},
                   {"id": "c", "dwell": ""}, "a", "", "d"],
         "interval": 1, "refresh_seconds": 5000,
         "audio": {"mode": "weird", "triggers": ["overdue_repeat", "bogus"],
                   "beep": {"tone": 123, "times": 9, "volume": 3,
                            "duration_ms": 1, "gap_ms": 99999},
                   "speak": {"rate": 9, "volume": -1, "routes": "yes", "max_chars": 5},
                   "min_gap_seconds": 99999, "repeat_seconds": -5},
         "extra": "drop me"}
    )
    by_id = {i["id"]: i for i in clamped["items"]}
    check("停留秒数收敛到 5–600", by_id["a"]["dwell"] == 5 and by_id["b"]["dwell"] == 600,
          str((by_id["a"]["dwell"], by_id["b"]["dwell"])))
    check("空停留保持 None（跟全局）", by_id["c"]["dwell"] is None)
    check("汇总周期非法值回退 None、offset 默认 0",
          by_id["a"]["period"] is None and by_id["a"]["offset"] == 0,
          str((by_id["a"]["period"], by_id["a"]["offset"])))

    period_cfg = screen_config.normalize(
        {"items": [
            {"id": "labor_summary", "period": "Month", "offset": -100},
            {"id": "labor", "period": "year", "offset": "2"},
            {"id": "overview", "period": None, "offset": None},
        ]}
    )
    period_by_id = {i["id"]: i for i in period_cfg["items"]}
    check("合法周期保留（大小写归一）", period_by_id["labor_summary"]["period"] == "month",
          str(period_by_id["labor_summary"]["period"]))
    check("周期偏移收敛到 -24–0",
          period_by_id["labor_summary"]["offset"] == -24
          and period_by_id["labor"]["offset"] == 0,
          str((period_by_id["labor_summary"]["offset"], period_by_id["labor"]["offset"])))
    check("非法周期回退 None", period_by_id["labor"]["period"] is None,
          str(period_by_id["labor"]["period"]))
    check("周期为 null 时偏移保持 0", period_by_id["overview"]["offset"] == 0)
    check("重复 / 空 id 被去掉", [i["id"] for i in clamped["items"]] == ["a", "b", "c", "d"],
          str([i["id"] for i in clamped["items"]]))
    check("全局间隔收敛到 5–300", clamped["interval"] == 5, clamped["interval"])
    check("刷新间隔收敛到 30–600", clamped["refresh_seconds"] == 600,
          clamped["refresh_seconds"])
    audio = clamped["audio"]
    check("声音模式非法值回退", audio["mode"] == "off", audio["mode"])
    check("触发项只保留枚举内",
          audio["triggers"] == ["overdue_repeat"], str(audio["triggers"]))
    check("提示音参数收敛",
          audio["beep"]["tone"] == 880 and audio["beep"]["times"] == 5
          and audio["beep"]["volume"] == 1.0 and audio["beep"]["duration_ms"] == 100
          and audio["beep"]["gap_ms"] == 2000, str(audio["beep"]))
    check("语音参数收敛",
          audio["speak"]["rate"] == 2.0 and audio["speak"]["volume"] == 0.0
          and audio["speak"]["routes"] is True and audio["speak"]["max_chars"] == 20,
          str(audio["speak"]))
    check("最小间隔 / 复播间隔收敛",
          audio["min_gap_seconds"] == 600 and audio["repeat_seconds"] == 0,
          str((audio["min_gap_seconds"], audio["repeat_seconds"])))
    check("未知字段被丢弃", "extra" not in clamped)

    layouts = {
        "labor": {"widgets": [{"id": "pg-lb-kpi"}, {"id": "pg-lb-table"}]},
        "overview": {"widgets": []},
    }
    saved = screen_config.sanitize_save(
        {"items": [
            {"id": "labor", "dwell": 20, "hidden": ["pg-lb-table", "nope", "pg-lb-table"]},
            {"id": "ghost"}, "overview", "labor",
        ]},
        default, layouts, known_ids={"labor", "overview"},
    )
    check("未知页面被丢弃",
          [i["id"] for i in saved["items"]] == ["labor", "overview"],
          str([i["id"] for i in saved["items"]]))
    check("隐藏组件按当前布局裁剪 + 去重",
          saved["items"][0]["hidden"] == ["pg-lb-table"], str(saved["items"][0]["hidden"]))
    check("停留秒数写入", saved["items"][0]["dwell"] == 20, str(saved["items"][0]["dwell"]))

    saved_period = screen_config.sanitize_save(
        {"items": [
            {"id": "labor", "period": "quarter", "offset": -1},
            {"id": "overview", "period": "nope", "offset": 5},
        ]},
        default, layouts, known_ids={"labor", "overview"},
    )
    saved_by_id = {i["id"]: i for i in saved_period["items"]}
    check("保存时保留汇总周期与期次",
          saved_by_id["labor"]["period"] == "quarter" and saved_by_id["labor"]["offset"] == -1,
          str((saved_by_id["labor"]["period"], saved_by_id["labor"]["offset"])))
    check("保存时非法周期回退 None",
          saved_by_id["overview"]["period"] is None, str(saved_by_id["overview"]["period"]))

    missing = screen_config.sanitize_save(
        {"items": [{"id": "labor", "hidden": ["pg-lb-table"]}]},
        default, {}, known_ids={"labor"},
    )
    check("布局不存在时清空隐藏项", missing["items"][0]["hidden"] == [],
          str(missing["items"][0]["hidden"]))

    too_many = screen_config.sanitize_save(
        {"items": ["x%d" % i for i in range(40)]},
        default, {}, known_ids={"x%d" % i for i in range(40)},
    )
    check("页面数量上限 20", len(too_many["items"]) == 20, str(len(too_many["items"])))

    layered = {"widgets": [{"id": "a"}, {"id": "b"}], "cols": 12}
    filtered = screen_config.filter_layout(layered, ["a"])
    check("按页隐藏组件", [w["id"] for w in filtered["widgets"]] == ["b"],
          str(filtered["widgets"]))
    check("过滤不修改原布局", [w["id"] for w in layered["widgets"]] == ["a", "b"],
          str(layered["widgets"]))
    check("布局其它字段保留", filtered.get("cols") == 12)
    check("没有隐藏项时原样返回",
          screen_config.filter_layout(layered, []) is layered)
    check("非布局对象安全返回", screen_config.filter_layout(None, ["a"]) == {})

    conn = meta_conn()
    check("未保存过时 load 返回默认",
          screen_config.load(conn)["interval"] == 15)
    conn.execute("INSERT INTO meta(key, value) VALUES('screen_config', ?)",
                 (json.dumps({"items": ["labor"], "interval": 8, "sound": True}),))
    loaded = screen_config.load(conn)
    check("load 自动升级旧配置",
          loaded["items"] == [
              {"id": "labor", "dwell": None, "hidden": [], "period": None, "offset": 0}
          ]
          and loaded["interval"] == 8 and loaded["audio"]["mode"] == "beep",
          str(loaded["items"]))
    conn.execute("UPDATE meta SET value='{oops' WHERE key='screen_config'")
    check("配置损坏时回退默认", screen_config.load(conn)["interval"] == 15)
    conn.close()

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
