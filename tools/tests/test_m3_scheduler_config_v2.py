# -*- coding: utf-8 -*-
"""调度配置 schema v2（多仓）校验单测：纯函数，不联网、不写库。"""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tools.dm_sync import scheduler  # noqa: E402

LIMITS = {"ship_tracking": 10, "receipt_putaway": 10}
WAREHOUSES = {
    "WMWHSE1": {"code": "WMWHSE1", "enabled": True},
    "WMWHSE2": {"code": "WMWHSE2", "enabled": True},
    "WMWHSE5": {"code": "WMWHSE5", "enabled": False},
}


def base():
    return {
        "version": 2, "enabled": True, "schedule_utc_offset": "+08:00",
        "workers": 2, "phase_count": 8,
        "warehouses": [
            {"code": "WMWHSE1", "enabled": True, "phase": 0,
             "active_start": "08:05", "active_end": "20:55",
             "ship": {"interval_min": 5, "window_days": 3},
             "receipt": {"interval_min": 20, "offset_ticks": 1, "window_days": 5}},
            {"code": "WMWHSE2", "enabled": True, "phase": 1,
             "active_start": "08:05", "active_end": "20:55",
             "ship": {"interval_min": 15, "window_days": 2},
             "receipt": {"interval_min": 20, "offset_ticks": 3, "window_days": 5}},
        ],
    }


def bad(cfg, word):
    try:
        scheduler.validate_business_config(cfg, query_limits=LIMITS, warehouses=WAREHOUSES)
    except scheduler.SchedulerError as exc:
        assert word in str(exc), "期望包含 %r，实际 %r" % (word, str(exc))
        return
    raise AssertionError("应当被拒绝：%s" % word)


def main():
    cfg = scheduler.validate_business_config(base(), query_limits=LIMITS, warehouses=WAREHOUSES)
    assert cfg["version"] == 2 and cfg["phase_count"] == 8 and cfg["workers"] == 2
    assert [w["code"] for w in cfg["warehouses"]] == ["WMWHSE1", "WMWHSE2"]
    assert cfg["warehouses"][1]["ship"]["interval_min"] == 15

    c = base(); c["warehouses"][1]["code"] = "WMWHSE1"; bad(c, "重复仓库")
    c = base(); c["warehouses"][0]["phase"] = 8; bad(c, "phase")
    c = base(); c["warehouses"][0]["phase"] = 1; c["phase_count"] = 1; bad(c, "phase")
    c = base(); c["warehouses"][0]["ship"]["interval_min"] = 7; bad(c, "5 的倍数")
    c = base(); c["warehouses"][0]["ship"]["window_days"] = 11; bad(c, "不能大于 10")
    c = base(); c["warehouses"][0]["receipt"]["offset_ticks"] = 4; bad(c, "offset_ticks")
    c = base(); c["warehouses"][0]["code"] = "WMWHSE5"; bad(c, "已停用")
    c = base(); c["warehouses"][0]["code"] = "WMWHSE99"; bad(c, "未知仓库")
    c = base(); c["workers"] = 5; bad(c, "workers")
    c = base(); c["enabled"] = "yes"; bad(c, "enabled")
    c = base(); c["warehouses"][0]["active_start"] = "08:05"; c["warehouses"][0]["active_end"] = "08:05"; bad(c, "不能相同")
    c = base(); c["warehouses"][0]["ship"]["speed"] = 1; bad(c, "只能包含")
    c = base(); c["warehouses"][0].pop("receipt"); bad(c, "缺少字段")
    c = base(); c["warehouses"].append(copy.deepcopy(c["warehouses"][0])); bad(c, "重复")

    v1 = scheduler.validate_business_config({
        "version": 1, "enabled": True, "warehouse": "WMWHSE1",
        "active_start": "08:05", "active_end": "20:55",
        "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
        "workers": 2, "schedule_utc_offset": "+08:00",
    }, query_limits=LIMITS, warehouses=WAREHOUSES)
    assert v1["version"] == 1 and v1["warehouse"] == "WMWHSE1"
    print("PASSED test_m3_scheduler_config_v2")


if __name__ == "__main__":
    main()
