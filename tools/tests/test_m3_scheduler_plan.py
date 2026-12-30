# -*- coding: utf-8 -*-
"""v2 调度到点计划 plan_due_tasks 纯函数单测。"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tools.dm_sync import scheduler  # noqa: E402

LIMITS = {"ship_tracking": 10, "receipt_putaway": 10}
WAREHOUSES = {"WMWHSE1": {"code": "WMWHSE1", "enabled": True},
              "WMWHSE2": {"code": "WMWHSE2", "enabled": True},
              "WMWHSE5": {"code": "WMWHSE5", "enabled": True}}


def base():
    return scheduler.validate_business_config({
        "version": 2, "enabled": True, "schedule_utc_offset": "+08:00",
        "workers": 2, "phase_count": 8,
        "warehouses": [
            {"code": "WMWHSE1", "enabled": True, "phase": 0,
             "active_start": "08:05", "active_end": "20:55",
             "ship": {"interval_min": 5, "window_days": 3},
             "receipt": {"interval_min": 20, "offset_ticks": 1, "window_days": 5}},
            {"code": "WMWHSE2", "enabled": True, "phase": 2,
             "active_start": "08:05", "active_end": "20:55",
             "ship": {"interval_min": 15, "window_days": 2},
             "receipt": {"interval_min": 20, "offset_ticks": 0, "window_days": 5}},
            {"code": "WMWHSE5", "enabled": True, "phase": 3,
             "active_start": "22:00", "active_end": "06:00",
             "ship": {"interval_min": 5, "window_days": 3},
             "receipt": {"interval_min": 30, "offset_ticks": 0, "window_days": 5}},
        ],
    }, query_limits=LIMITS, warehouses=WAREHOUSES)


def at(h, m):
    return datetime.datetime(2026, 12, 30, h, m)


def keys(tasks):
    return [(t["kind"], t["warehouse_code"]) for t in tasks]


def main():
    scheduler.SNAPSHOT_PLAN_ENABLED = True
    cfg = base()
    # 08:05 tick 0：WMWHSE1 发运+入库(offset1 不满足)；WMWHSE2 发运+入库(offset0)；WMWHSE5 跨夜仓此时不在时段内
    t = scheduler.plan_due_tasks(cfg, at(8, 5))
    assert ("ship", "WMWHSE1") in keys(t) and ("receipt", "WMWHSE1") not in keys(t)
    assert ("ship", "WMWHSE2") in keys(t) and ("receipt", "WMWHSE2") in keys(t)
    assert all(x["warehouse_code"] != "WMWHSE5" for x in t)
    assert t == sorted(t, key=lambda x: (x["release_after_seconds"], x["kind"] != "ship", x["warehouse_code"]))
    r1 = [x for x in t if x["warehouse_code"] == "WMWHSE1"][0]
    r2 = [x for x in t if x["warehouse_code"] == "WMWHSE2"][0]
    assert r1["release_after_seconds"] == 0 and r2["release_after_seconds"] == 60

    # 08:10 tick 1：WMWHSE1 发运到期 + 入库 offset=1 到期；WMWHSE2 发运 15min 不到、入库 offset0 不到
    t = scheduler.plan_due_tasks(cfg, at(8, 10))
    assert ("ship", "WMWHSE1") in keys(t) and ("receipt", "WMWHSE1") in keys(t)
    assert ("ship", "WMWHSE2") not in keys(t) and ("receipt", "WMWHSE2") not in keys(t)
    # 状态快照跟随 receipt 到点，同仓内顺序为 发运→入库→3 个快照
    assert keys(t) == [("ship", "WMWHSE1"), ("receipt", "WMWHSE1"),
                       ("snapshot", "WMWHSE1"), ("snapshot", "WMWHSE1"), ("snapshot", "WMWHSE1")], keys(t)
    assert [(x["query_code"], x["window_days"], x["interval_min"]) for x in t if x["kind"] == "snapshot"] == [
        ("unreceived_balance", 14, 20), ("box_status", 14, 20), ("box_unshipped", 14, 20)]

    # 08:15 tick 2：WMWHSE1 仍只发运；WMWHSE2 发运(15min)/入库(20min)均不到期
    t = scheduler.plan_due_tasks(cfg, at(8, 15))
    assert ("ship", "WMWHSE1") in keys(t) and ("receipt", "WMWHSE1") not in keys(t)
    assert all(x["warehouse_code"] != "WMWHSE2" for x in t)
    # 08:20 tick 3：WMWHSE2 发运到期(3%3==0)；WMWHSE1 入库不到期(tick%4==1 才到期)
    t = scheduler.plan_due_tasks(cfg, at(8, 20))
    assert ("ship", "WMWHSE2") in keys(t) and ("receipt", "WMWHSE2") not in keys(t)
    assert ("receipt", "WMWHSE1") not in keys(t) and all(x["warehouse_code"] != "WMWHSE5" for x in t)
    # 08:30 tick 5：WMWHSE1 入库到期(5%4==1)；WMWHSE2 入库到期(4%4==0)
    t = scheduler.plan_due_tasks(cfg, at(8, 30))
    assert ("receipt", "WMWHSE1") in keys(t)
    t = scheduler.plan_due_tasks(cfg, at(8, 25))
    assert ("receipt", "WMWHSE1") not in keys(t) and ("receipt", "WMWHSE2") in keys(t)

    # 时段外无任务；跨夜仓 02:00 在时段内、tick=(120+1440-1320)//5=48
    assert scheduler.plan_due_tasks(cfg, at(8, 0)) == []
    assert scheduler.plan_due_tasks(cfg, at(21, 0)) == []
    t = scheduler.plan_due_tasks(cfg, at(2, 0))
    assert keys(t) == [("ship", "WMWHSE5"), ("receipt", "WMWHSE5"),
                       ("snapshot", "WMWHSE5"), ("snapshot", "WMWHSE5"), ("snapshot", "WMWHSE5")] and t[0]["tick_index"] == 48

    # 总开关关闭 / 单仓停用不产生任务
    c2 = base(); c2["enabled"] = False; assert scheduler.plan_due_tasks(c2, at(8, 5)) == []
    c3 = base(); c3["warehouses"][0]["enabled"] = False
    assert all(x["warehouse_code"] != "WMWHSE1" for x in scheduler.plan_due_tasks(c3, at(8, 5)))

    # 非 5 分钟整点时刻：按 floor tick 计算（08:07 视为 tick 0）
    assert ("ship", "WMWHSE1") in keys(scheduler.plan_due_tasks(cfg, at(8, 7)))
    print("PASSED test_m3_scheduler_plan")


if __name__ == "__main__":
    main()
