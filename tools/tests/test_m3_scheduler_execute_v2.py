# -*- coding: utf-8 -*-
"""v2 多仓执行器单测：到点任务、相位错峰、失败退避、idle/时段外；不联网、临时目录隔离。"""
import datetime
import json
import logging
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tools.dm_sync import scheduler  # noqa: E402

TZ = datetime.timezone(datetime.timedelta(hours=8))
WAREHOUSES = {"WMWHSE1": {"code": "WMWHSE1", "enabled": True},
              "WMWHSE2": {"code": "WMWHSE2", "enabled": True}}


def at(h, m):
    return datetime.datetime(2026, 12, 30, h, m, tzinfo=TZ)


def make_cfg(ship1=5, receipt1_offset=1, phase_count=2):
    cfg = scheduler.validate_business_config({
        "version": 2, "enabled": True, "schedule_utc_offset": "+08:00",
        "workers": 2, "phase_count": phase_count,
        "warehouses": [
            {"code": "WMWHSE1", "enabled": True, "phase": 0,
             "active_start": "08:05", "active_end": "20:55",
             "ship": {"interval_min": ship1, "window_days": 3},
             "receipt": {"interval_min": 20, "offset_ticks": receipt1_offset, "window_days": 5}},
            {"code": "WMWHSE2", "enabled": phase_count > 1, "phase": 1,
             "active_start": "08:05", "active_end": "20:55",
             "ship": {"interval_min": 15, "window_days": 2},
             "receipt": {"interval_min": 20, "offset_ticks": 0, "window_days": 5}},
        ],
    }, query_limits={"ship_tracking": 10, "receipt_putaway": 10}, warehouses=WAREHOUSES)
    cfg["cloud_base_url"] = "http://example.invalid"
    return cfg


def make_runner(calls, fail_codes=()):
    def runner(**kwargs):
        code = kwargs["warehouse_codes"][0]
        q = kwargs["query_codes"][0]
        calls.append((code, q))
        if code in fail_codes:
            return {"summary": {"tasks": 1, "ok": 0, "failed": 1},
                    "tasks": [{"query_code": q, "warehouse_code": code, "status": "failed", "error": "boom"}]}
        return {"summary": {"tasks": 1, "ok": 1, "failed": 0},
                "tasks": [{"query_code": q, "warehouse_code": code, "status": "ok"}]}
    return runner


def make_concurrent_runner(calls, lock, state, barrier):
    """两个仓同时在跑才会在 barrier 处凑齐；串行实现会等满 barrier 超时并报错。"""
    def runner(**kwargs):
        code = kwargs["warehouse_codes"][0]
        q = kwargs["query_codes"][0]
        with lock:
            calls.append((code, q))
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            barrier.wait(timeout=5)
        finally:
            with lock:
                state["active"] -= 1
        return {"summary": {"tasks": 1, "ok": 1, "failed": 0},
                "tasks": [{"query_code": q, "warehouse_code": code, "status": "ok"}]}
    return runner


def run(cfg, now, tmp, runner, sleeps=None):
    return scheduler.execute_scheduled(
        cfg, now=now, runner_fn=runner, cloud_factory=lambda base_url=None: object(),
        logger=logging.getLogger("test-v2"), lock_path=os.path.join(tmp, "scheduler.lock"),
        state_path=os.path.join(tmp, "scheduler_last.json"),
        sleep_fn=(sleeps.append if sleeps is not None else (lambda s: None)),
    )


def main():
    scheduler.SNAPSHOT_PLAN_ENABLED = True
    tmp = tempfile.mkdtemp(prefix="m3sched_")
    try:
        lg = logging.getLogger("test-v2")
        lg.addHandler(logging.NullHandler())
        lg.propagate = False
        cfg = make_cfg()
        calls, sleeps = [], []
        st = run(cfg, at(8, 5), tmp, make_runner(calls), sleeps)
        assert st["status"] == "ok", st
        assert st["version"] if "version" in st else True
        # 不同仓并发后跨仓完成顺序不固定；同仓内保持“先发运后入库”。
        snap = ["unreceived_balance", "box_status", "box_unshipped"]
        assert sorted(calls) == sorted([("WMWHSE1", "ship_tracking"), ("WMWHSE2", "ship_tracking"),
                                        ("WMWHSE2", "receipt_putaway")] + [("WMWHSE2", q) for q in snap]), calls
        assert [c for c in calls if c[0] == "WMWHSE2"] == [
            ("WMWHSE2", "ship_tracking"), ("WMWHSE2", "receipt_putaway")] + [("WMWHSE2", q) for q in snap], calls
        # 状态文件里的 queries 始终按计划顺序（相位、发运优先、仓编码）排列，不受线程完成顺序影响。
        assert [(q["warehouse_code"], q["query_code"]) for q in st["queries"]] == [
            ("WMWHSE1", "ship_tracking"), ("WMWHSE2", "ship_tracking"),
            ("WMWHSE2", "receipt_putaway")] + [("WMWHSE2", q) for q in snap], st["queries"]
        assert all(q["status"] == "ok" for q in st["queries"]) and len(st["queries"]) == 6
        # 相位释放：W2 phase=1，step=240//2=120 → 只应有一次约 120 秒的等待
        assert len(sleeps) >= 1 and all(0 < s <= 120 for s in sleeps), sleeps
        assert os.path.exists(os.path.join(tmp, "scheduler_last.json"))
        assert json.loads(open(os.path.join(tmp, "scheduler_last.json"), encoding="utf-8").read())["status"] == "ok"

        # 08:10 tick1：W1 发运+入库(offset1)；W2 无任务
        calls = []; st = run(cfg, at(8, 10), tmp, make_runner(calls))
        assert calls == [("WMWHSE1", "ship_tracking"), ("WMWHSE1", "receipt_putaway")] + [
            ("WMWHSE1", q) for q in ["unreceived_balance", "box_status", "box_unshipped"]], calls
        assert st["status"] == "ok"
        assert [q["window_days"] for q in st["queries"] if q["kind"] == "snapshot"] == [14, 14, 14]

        # 失败退避：W1 失败 → 08:05 起 5 分钟内跳过；08:10 重试再失败 → 10 分钟
        tmp2 = os.path.join(tmp, "bf"); os.makedirs(tmp2)
        calls = []
        st = run(cfg, at(8, 5), tmp2, make_runner(calls, fail_codes=("WMWHSE1",)))
        assert st["status"] == "failed" and ("WMWHSE1", "ship_tracking") in calls
        bf = json.loads(open(os.path.join(tmp2, "scheduler_backoff_v2.json"), encoding="utf-8").read())
        assert bf["WMWHSE1"]["failures"] == 1 and bf["WMWHSE1"]["until"] == "2026-12-30 08:10:00", bf
        assert "WMWHSE2" not in bf
        calls = []
        st = run(cfg, at(8, 6), tmp2, make_runner(calls, fail_codes=("WMWHSE1",)))
        assert st["status"] == "ok", st
        assert ("WMWHSE1", "ship_tracking") not in calls and calls == [
            ("WMWHSE2", "ship_tracking"), ("WMWHSE2", "receipt_putaway"),
            ("WMWHSE2", "unreceived_balance"), ("WMWHSE2", "box_status"), ("WMWHSE2", "box_unshipped")], calls
        assert st["skipped"] and st["skipped"][0]["warehouse_code"] == "WMWHSE1" and st["skipped"][0]["reason"] == "backoff"
        calls = []
        st = run(cfg, at(8, 10), tmp2, make_runner(calls, fail_codes=("WMWHSE1",)))
        # 同一 tick 内 W1 发运失败后立即进入退避，W1 入库任务本轮直接跳过不再打源库
        assert calls == [("WMWHSE1", "ship_tracking")], calls
        assert any(s["warehouse_code"] == "WMWHSE1" and s["query_code"] == "receipt_putaway" for s in st["skipped"]), st["skipped"]
        bf = json.loads(open(os.path.join(tmp2, "scheduler_backoff_v2.json"), encoding="utf-8").read())
        assert bf["WMWHSE1"]["failures"] == 2 and bf["WMWHSE1"]["until"] == "2026-12-30 08:20:00", bf

        # 成功一次即清零退避：08:20 退避到期后重试成功
        calls = []
        st = run(cfg, at(8, 20), tmp2, make_runner(calls))
        assert st["status"] == "ok", st
        assert ("WMWHSE1", "ship_tracking") in calls, calls
        bf = json.loads(open(os.path.join(tmp2, "scheduler_backoff_v2.json"), encoding="utf-8").read())
        assert "WMWHSE1" not in bf

        # 并发：workers=2 时两个仓（phase=0，同 tick 到期）必须同时在跑；worker 线程通过 barrier 相互等待。
        tmp3 = os.path.join(tmp, "par"); os.makedirs(tmp3)
        cfg_par = make_cfg()
        cfg_par["warehouses"][0]["phase"] = 0
        cfg_par["warehouses"][1]["phase"] = 0
        # tick0 两仓各只有发运（入库 offset=1 不到期），便于 barrier(2) 验证两仓同时在跑。
        cfg_par["warehouses"][0]["receipt"]["offset_ticks"] = 1
        cfg_par["warehouses"][1]["receipt"]["offset_ticks"] = 1
        lock = threading.Lock(); par = {"active": 0, "peak": 0}; calls = []
        barrier = threading.Barrier(2)
        st = run(cfg_par, at(8, 5), tmp3, make_concurrent_runner(calls, lock, par, barrier))
        assert st["status"] == "ok", st
        assert par["peak"] == 2, par
        assert sorted(calls) == [("WMWHSE1", "ship_tracking"), ("WMWHSE2", "ship_tracking")], calls
        print("PASSED test_m3_scheduler_execute_v2_concurrency peak=%s" % par["peak"])

        # 时段外不执行、不写状态
        calls = []
        st = run(cfg, at(21, 0), tmp, make_runner(calls))
        assert st["status"] == "outside_active_window" and calls == []
        # idle：时段内但没有到期任务（ship=15min 在 tick1 不到期；receipt offset=2 在 tick1 也不到期）
        cfg_idle = make_cfg(ship1=15, receipt1_offset=2)
        calls = []
        st = run(cfg_idle, at(8, 10), tmp, make_runner(calls))
        assert st["status"] == "idle" and calls == [] and st["queries"] == [], st
        # 总开关关闭
        cfg_off = make_cfg(); cfg_off["enabled"] = False
        assert run(cfg_off, at(8, 5), tmp, make_runner([]))["status"] == "disabled"
        print("PASSED test_m3_scheduler_execute_v2")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
