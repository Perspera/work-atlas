# -*- coding: utf-8 -*-
"""DM 同步增量水位离线测试：全 fake runner / 临时目录，不联网、不碰真实配置与库。"""
import argparse
import contextlib
import datetime
import io
import json
import logging
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.dm_sync import scheduler, watermark  # noqa: E402

TZ = datetime.timezone(datetime.timedelta(hours=8))
RT1 = {"code": "WMWHSE1", "schema": "wmswh1", "ds_id": 5}
RT2 = {"code": "WMWHSE2", "schema": "wmswh2", "ds_id": 5}
LOG = logging.getLogger("test-dm-watermark")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False

PASSED = 0
FAILED = 0
FAILURES = []


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        FAILURES.append(name + ((" :: " + str(detail)) if detail else ""))
        print("FAIL " + FAILURES[-1])


def at(h, m, day=30):
    return datetime.datetime(2026, 12, day, h, m, tzinfo=TZ)


def epoch(h, m, day=30):
    return int(at(h, m, day).timestamp())


def make_v1(watermark_raw=None, rolling=None, offset="+08:00"):
    raw = {
        "version": 1, "enabled": True, "warehouse": "WMWHSE1",
        "active_start": "00:00", "active_end": "23:59",
        "rolling_days": rolling or {"ship_tracking": 3, "receipt_putaway": 5},
        "workers": 1, "schedule_utc_offset": offset,
        "cloud_base_url": "http://example.invalid",
    }
    if watermark_raw is not None:
        raw["watermark"] = watermark_raw
    return scheduler.validate_config(raw)


def make_v2(watermark_raw=None, whs=None):
    raw = {
        "version": 2, "enabled": True, "schedule_utc_offset": "+08:00",
        "workers": 2, "phase_count": 1,
        "warehouses": whs or [
            {"code": "WMWHSE1", "enabled": True, "phase": 0,
             "active_start": "00:00", "active_end": "23:59",
             "ship": {"interval_min": 5, "window_days": 3},
             "receipt": {"interval_min": 5, "offset_ticks": 0, "window_days": 5}},
        ],
    }
    if watermark_raw is not None:
        raw["watermark"] = watermark_raw
    wh_map = {w["code"]: {"code": w["code"], "enabled": True} for w in raw["warehouses"]}
    cfg = scheduler.validate_business_config(
        raw, query_limits={"ship_tracking": 10, "receipt_putaway": 10}, warehouses=wh_map
    )
    cfg["cloud_base_url"] = "http://example.invalid"
    return cfg


def make_runner(calls, task_status="applied", summary_ok=True, run_id="run-1",
                fail_codes=(), duplicate=False):
    def runner(**kwargs):
        code = kwargs["warehouse_codes"][0]
        query = kwargs["query_codes"][0]
        calls.append({
            "warehouse": code, "query": query,
            "window_start": kwargs["window_start"], "window_end": kwargs["window_end"],
        })
        failed = (code, query) in fail_codes
        status = "failed" if failed else task_status
        ok = 1 if (summary_ok and not failed) else 0
        task = {
            "query_code": query, "warehouse_code": code, "status": status,
            "run_id": "%s-%s-%s" % (run_id, code, query), "expected_rows": 2,
        }
        if duplicate:
            task["duplicate_apply"] = True
        if failed:
            task["error"] = "boom"
        return {
            "summary": {"tasks": 1, "ok": ok, "failed": 0 if ok else 1},
            "tasks": [task],
        }
    return runner


def run(cfg, now, tmp, runner, force_full=False, schema_runtime=(RT1,)):
    return scheduler.execute_scheduled(
        cfg, now=now, runner_fn=runner,
        cloud_factory=lambda base_url=None: object(),
        logger=LOG, lock_path=os.path.join(tmp, "scheduler.lock"),
        state_path=os.path.join(tmp, "scheduler_last.json"),
        runtime_warehouse=schema_runtime[0] if cfg.get("version") != 2 else None,
        runtime_warehouses=list(schema_runtime) if cfg.get("version") == 2 else None,
        sleep_fn=lambda s: None,
        force_full=force_full,
    )


def qstate(state, query, warehouse="WMWHSE1"):
    for item in state.get("queries", []):
        if item.get("query_code") == query and item.get("warehouse_code", "WMWHSE1") == warehouse:
            return item
    return None


def read_state(tmp):
    return json.loads(open(os.path.join(tmp, "watermark_state.json"), encoding="utf-8").read())


def read_entry(tmp, key):
    return read_state(tmp)["entries"][key]


WM = {"enabled": True, "overlap_seconds": 600, "full_reconcile_minutes": 60}


def test_first_run_and_advance(tmp):
    cfg = make_v1(WM)
    calls = []
    st = run(cfg, at(10, 0), tmp, make_runner(calls))
    ship = qstate(st, "ship_tracking")
    rec = qstate(st, "receipt_putaway")
    check("首次整窗-发运窗口起点=now-3天", ship["window_start"] == "2026-12-27 10:00:00", ship)
    check("首次整窗-发运窗口终点=now", ship["window_end"] == "2026-12-30 10:00:00", ship)
    check("首次整窗-收货窗口起点=now-5天", rec["window_start"] == "2026-12-25 10:00:00", rec)
    check("首次整窗-原因 first_run", ship["watermark"]["reason"] == "first_run", ship["watermark"])
    check("首次成功-推进发运水位", ship["watermark"]["advanced"] is True
          and ship["watermark"]["watermark_after"] == epoch(10, 0), ship["watermark"])
    entry = read_entry(tmp, "WMWHSE1|ship_tracking")
    check("状态文件记录 UTC epoch 水位与窗口文本",
          entry["watermark_epoch"] == epoch(10, 0)
          and entry["window_end"] == "2026-12-30 10:00:00"
          and entry["last_full_epoch"] == epoch(10, 0), entry)
    check("状态文件记录运行时区与指纹", entry["schedule_utc_offset"] == "+08:00"
          and len(entry["fingerprint"]) == 64, entry)

    calls = []
    st = run(cfg, at(10, 5), tmp, make_runner(calls))
    ship = qstate(st, "ship_tracking")
    check("成功后-下一轮增量窗口=[水位-overlap, now)",
          ship["window_start"] == "2026-12-30 09:50:00"
          and ship["window_end"] == "2026-12-30 10:05:00", ship)
    check("成功后-模式 incremental 且水位推进到 now",
          ship["watermark"]["mode"] == "incremental"
          and ship["watermark"]["watermark_before"] == epoch(10, 0)
          and ship["watermark"]["watermark_after"] == epoch(10, 5), ship["watermark"])
    for call in calls:
        check("调用传给 runner 的窗口为增量窗口 " + call["query"],
              call["window_start"].startswith("2026-12-30 09:50:00"), call)
    check("状态文件水位已推进", read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 5))
    check("发运与收货水位相互独立",
          read_entry(tmp, "WMWHSE1|receipt_putaway")["watermark_epoch"] == epoch(10, 5))

    # 无周期性整窗对账时 overlap 覆盖整窗（安全退化，不减量）
    cfg_nofull = make_v1({"enabled": True, "overlap_seconds": 600, "full_reconcile_minutes": 0})
    tmp_nf = os.path.join(tmp, "nofull")
    os.makedirs(tmp_nf)
    run(cfg_nofull, at(10, 0), tmp_nf, make_runner([]))
    st = run(cfg_nofull, at(10, 5), tmp_nf, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("backtracks 查询 full_reconcile=0 时自动回退整窗",
          ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "overlap_covers_full_window"
          and ship["window_start"] == "2026-12-27 10:05:00", ship)


def test_failure_does_not_advance(tmp):
    cfg = make_v1(WM)
    run(cfg, at(10, 0), tmp, make_runner([]))
    run(cfg, at(10, 5), tmp, make_runner([]))
    before = read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"]
    # 发运失败、收货成功
    st = run(cfg, at(10, 10), tmp, make_runner([], fail_codes={("WMWHSE1", "ship_tracking")}))
    ship, rec = qstate(st, "ship_tracking"), qstate(st, "receipt_putaway")
    check("失败不推进-发运未推进", ship["watermark"]["advanced"] is False
          and read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == before, ship["watermark"])
    check("失败不推进-同轮收货仍成功推进",
          rec["watermark"]["advanced"] is True
          and read_entry(tmp, "WMWHSE1|receipt_putaway")["watermark_epoch"] == epoch(10, 10))
    check("失败不推进-状态表 status failed", st["status"] == "failed")

    # 异常不推进
    before = read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"]

    def boom(**kwargs):
        raise RuntimeError("network down")
    st = run(cfg, at(10, 15), tmp, boom)
    check("异常不推进", st["status"] == "failed"
          and read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == before)
    # 下轮计划仍从旧水位（10:05 后未推进）开始：10:05-600s=09:55
    st = run(cfg, at(10, 15), tmp, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("失败后下轮使用未推进的旧水位（含 overlap）",
          ship["watermark"]["mode"] == "incremental"
          and ship["watermark"]["watermark_before"] == before
          and ship["window_start"] == "2026-12-30 09:55:00", ship)

    # 未 committed / 未切换配置：summary 可能 ok，但 task.status 不是 applied → 不推进
    tmp2 = os.path.join(tmp, "notcommitted")
    os.makedirs(tmp2)
    st = run(cfg, at(10, 0), tmp2, make_runner([], task_status="committed"))
    ship = qstate(st, "ship_tracking")
    check("未 committed 不推进", st["status"] == "ok"
          and ship["watermark"]["advanced"] is False
          and not os.path.exists(os.path.join(tmp2, "watermark_state.json")), ship["watermark"])
    st = run(cfg, at(10, 5), tmp2, make_runner([], task_status="committed"))
    ship = qstate(st, "ship_tracking")
    check("未 committed 下轮仍首次整窗", ship["watermark"]["reason"] == "first_run"
          and ship["window_start"] == "2026-12-27 10:05:00", ship["watermark"])


def test_overlap_and_late_data(tmp):
    cfg = make_v1(WM)
    run(cfg, at(10, 0), tmp, make_runner([]))
    st = run(cfg, at(10, 5), tmp, make_runner([]))
    ship = qstate(st, "ship_tracking")
    # 迟到数据 ENTRYDT=09:58（在 overlap 内）→ 被 09:50 起的增量窗口覆盖
    check("overlap 吸收晚到数据（09:58 落在增量窗口内）",
          ship["window_start"] <= "2026-12-30 09:58:00" < ship["window_end"], ship)
    # 更老的晚到行 ENTRYDT=09:40（在 overlap 之外）→ 增量窗口不覆盖，需等周期整窗
    check("overlap 之外的更老晚到行增量窗口不覆盖",
          not (ship["window_start"] <= "2026-12-30 09:40:00" < ship["window_end"]), ship)
    # 10:06→10:11… 连续到 11:00 触发 scheduled_full_reconcile（距上次 full 10:00 满 60 分钟）
    for minute in (10, 15, 20, 25, 30, 35, 40, 45, 50, 55):
        st = run(cfg, at(10, minute), tmp, make_runner([]))
        ship = qstate(st, "ship_tracking")
        expected_start = (at(10, minute) - datetime.timedelta(minutes=15)).strftime(
            "%Y-%m-%d %H:%M:%S")
        check("对账前 %02d 分仍为增量且窗口=[水位-overlap, now)" % minute,
              ship["watermark"]["mode"] == "incremental"
              and ship["window_start"] == expected_start, ship)
    st = run(cfg, at(11, 0), tmp, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("满 full_reconcile_minutes 自动整窗对账（覆盖老行更新）",
          ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "scheduled_full_reconcile"
          and ship["window_start"] == "2026-12-27 11:00:00"
          and ship["watermark"]["advanced"] is True, ship)
    check("整窗对账后 last_full_epoch 刷新",
          read_entry(tmp, "WMWHSE1|ship_tracking")["last_full_epoch"] == epoch(11, 0))


def test_clock_rollback_future_corrupt(tmp):
    cfg = make_v1(WM)
    run(cfg, at(10, 30), tmp, make_runner([]))
    entry = read_entry(tmp, "WMWHSE1|ship_tracking")
    check("正常成功后水位=10:30", entry["watermark_epoch"] == epoch(10, 30))

    # 时钟回退：now 早于水位
    calls = []
    st = run(cfg, at(10, 0), tmp, make_runner(calls))
    ship = qstate(st, "ship_tracking")
    check("时钟回退→整窗 watermark_in_future",
          ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "watermark_in_future"
          and ship["window_start"] == "2026-12-27 10:00:00"
          and ship["window_end"] == "2026-12-30 10:00:00", ship)
    check("时钟回退整窗成功后不倒退水位（保持 10:30，避免重复回溯）",
          read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 30))
    st = run(cfg, at(10, 5), tmp, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("时钟仍早于水位时继续整窗（watermark_in_future）",
          ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "watermark_in_future", ship["watermark"])

    # 手工构造未来水位（窗口文本与 epoch 自洽）
    tmp_f = os.path.join(tmp, "future")
    os.makedirs(tmp_f)
    run(cfg, at(10, 0), tmp_f, make_runner([]))
    st_data = read_state(tmp_f)
    future = epoch(11, 0)
    st_data["entries"]["WMWHSE1|ship_tracking"].update({
        "watermark_epoch": future, "window_end": "2026-12-30 11:00:00",
        "last_window_start": "2026-12-27 11:00:00", "last_window_end": "2026-12-30 11:00:00",
    })
    with open(os.path.join(tmp_f, "watermark_state.json"), "w", encoding="utf-8") as fh:
        json.dump(st_data, fh, ensure_ascii=False)
    st = run(cfg, at(10, 0), tmp_f, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("未来水位→整窗 watermark_in_future",
          ship["watermark"]["reason"] == "watermark_in_future"
          and ship["watermark"]["mode"] == "full", ship["watermark"])

    # 损坏 JSON
    tmp_c = os.path.join(tmp, "corrupt")
    os.makedirs(tmp_c)
    with open(os.path.join(tmp_c, "watermark_state.json"), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    st = run(cfg, at(10, 0), tmp_c, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("损坏状态→整窗 state_corrupt",
          ship["watermark"]["reason"] == "state_corrupt"
          and ship["watermark"]["mode"] == "full"
          and ship["window_start"] == "2026-12-27 10:00:00", ship["watermark"])
    check("损坏状态成功后已重写有效状态",
          read_entry(tmp_c, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 0))
    st = run(cfg, at(10, 5), tmp_c, make_runner([]))
    check("损坏恢复后下一轮恢复增量",
          qstate(st, "ship_tracking")["watermark"]["mode"] == "incremental")

    # 结构损坏：window_end 文本与 epoch 不自洽
    tmp_i = os.path.join(tmp, "invalid")
    os.makedirs(tmp_i)
    run(cfg, at(10, 0), tmp_i, make_runner([]))
    data = read_state(tmp_i)
    data["entries"]["WMWHSE1|ship_tracking"]["window_end"] = "2026-12-30 10:05:00"
    with open(os.path.join(tmp_i, "watermark_state.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    st = run(cfg, at(10, 5), tmp_i, make_runner([]))
    check("窗口文本与 epoch 不一致→整窗 state_invalid",
          qstate(st, "ship_tracking")["watermark"]["reason"] == "state_invalid", qstate(st, "ship_tracking"))

    # 状态版本不支持
    data = read_state(tmp_i)
    data["version"] = 99
    with open(os.path.join(tmp_i, "watermark_state.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    st = run(cfg, at(10, 5), tmp_i, make_runner([]))
    check("未知状态版本→整窗 state_corrupt",
          qstate(st, "ship_tracking")["watermark"]["reason"] == "state_corrupt")

    # 时钟/时区语义：now 按 schedule_utc_offset 解释，同一墙钟在东京(+09)比北京(+08)早 1 小时。
    # 状态按 +08 记录 10:30；切换到 +09 时 now=北京 11:30（东京 12:30）绝对时刻更晚，
    # 但指纹不同（offset 变化）必须先整窗，避免混用本机时区/偏移。
    tmp_tz = os.path.join(tmp, "tz")
    os.makedirs(tmp_tz)
    run(cfg, at(10, 30), tmp_tz, make_runner([]))
    check("epoch 与运行时区一致：+08 10:30 = UTC 02:30",
          read_entry(tmp_tz, "WMWHSE1|ship_tracking")["watermark_epoch"]
          == int(datetime.datetime(2026, 12, 30, 2, 30, tzinfo=datetime.timezone.utc).timestamp()))
    cfg_tokyo = make_v1(WM, offset="+09:00")
    st = run(cfg_tokyo, at(10, 35), tmp_tz, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("时区配置变化→整窗 config_changed 且使用新时区窗口",
          ship["watermark"]["reason"] == "config_changed"
          and ship["window_end"] == "2026-12-30 11:35:00"
          and read_entry(tmp_tz, "WMWHSE1|ship_tracking")["schedule_utc_offset"] == "+09:00", ship)


def test_config_query_isolation(tmp):
    cfg = make_v1(WM)
    run(cfg, at(10, 0), tmp, make_runner([]))
    # 锁：后 5 分钟增量
    run(cfg, at(10, 5), tmp, make_runner([]))
    # 只改发运滚动天数 3→4：发运指纹变化整窗，收货仍增量
    cfg2 = make_v1(WM, rolling={"ship_tracking": 4, "receipt_putaway": 5})
    st = run(cfg2, at(10, 10), tmp, make_runner([]))
    ship, rec = qstate(st, "ship_tracking"), qstate(st, "receipt_putaway")
    check("滚动天数变化仅影响对应查询：发运 config_changed 整窗",
          ship["watermark"]["reason"] == "config_changed"
          and ship["watermark"]["mode"] == "full"
          and ship["window_start"] == "2026-12-26 10:10:00", ship)
    check("未变化的收货仍增量", rec["watermark"]["mode"] == "incremental"
          and rec["window_start"] == "2026-12-30 09:55:00", rec)
    st = run(cfg2, at(10, 15), tmp, make_runner([]))
    check("发运更新指纹后恢复增量", qstate(st, "ship_tracking")["watermark"]["mode"] == "incremental")

    # 查询白名单：只允许发运走水位，收货 not_applicable 且不写状态
    tmp2 = os.path.join(tmp, "allow")
    os.makedirs(tmp2)
    cfg_allow = make_v1({"enabled": True, "overlap_seconds": 600,
                         "full_reconcile_minutes": 60, "queries": ["ship_tracking"]})
    st = run(cfg_allow, at(10, 0), tmp2, make_runner([]))
    ship, rec = qstate(st, "ship_tracking"), qstate(st, "receipt_putaway")
    check("查询白名单：发运跟踪", ship["watermark"]["tracked"] is True
          and ship["watermark"]["advanced"] is True)
    check("查询白名单：收货不参与水位（整窗、不记录）",
          rec["watermark"]["tracked"] is False
          and rec["watermark"]["reason"] == "not_applicable"
          and rec["window_start"] == "2026-12-25 10:00:00"
          and "WMWHSE1|receipt_putaway" not in read_state(tmp2)["entries"], rec["watermark"])
    st = run(cfg_allow, at(10, 5), tmp2, make_runner([]))
    rec = qstate(st, "receipt_putaway")
    check("查询白名单：收货下轮仍整窗",
          rec["watermark"]["reason"] == "not_applicable"
          and rec["window_start"] == "2026-12-25 10:05:00", rec)

    # 已停用/剩余查询不参与：配置成 enabled False 时完全不读不写状态
    tmp3 = os.path.join(tmp, "disabled")
    os.makedirs(tmp3)
    cfg_off = make_v1({"enabled": False})
    st = run(cfg_off, at(10, 0), tmp3, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("watermark.enabled=false 时整窗且不写状态",
          ship["window_start"] == "2026-12-27 10:00:00"
          and ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "disabled"
          and not os.path.exists(os.path.join(tmp3, "watermark_state.json")))
    # 未配置 watermark 字段的旧配置同样整窗且不写状态
    tmp4 = os.path.join(tmp, "legacy")
    os.makedirs(tmp4)
    cfg_legacy = make_v1(None)
    st = run(cfg_legacy, at(10, 0), tmp4, make_runner([]))
    check("旧配置无 watermark 字段→整窗、不写状态、不崩",
          "watermark" not in cfg_legacy
          and qstate(st, "ship_tracking")["window_start"] == "2026-12-27 10:00:00"
          and not os.path.exists(os.path.join(tmp4, "watermark_state.json")))

    # full_replay 配置：持续强制整窗，互不影响其他查询（仅发运演练）
    tmp5 = os.path.join(tmp, "replay")
    os.makedirs(tmp5)
    cfg_replay = make_v1({"enabled": True, "overlap_seconds": 600,
                          "full_reconcile_minutes": 60, "full_replay": True})
    run(cfg_replay, at(10, 0), tmp5, make_runner([]))
    st = run(cfg_replay, at(10, 5), tmp5, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("watermark.full_replay=true 每轮整窗",
          ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "full_replay_config"
          and ship["window_start"] == "2026-12-27 10:05:00", ship)
    # 去掉 full_replay、同指纹恢复增量（保留水位）
    cfg_resume = make_v1({"enabled": True, "overlap_seconds": 600, "full_reconcile_minutes": 60})
    st = run(cfg_resume, at(10, 10), tmp5, make_runner([]))
    ship = qstate(st, "ship_tracking")
    check("关闭 full_replay 后恢复增量，水位取最近一次整窗",
          ship["watermark"]["mode"] == "incremental"
          and ship["watermark"]["watermark_before"] == epoch(10, 5)
          and ship["window_start"] == "2026-12-30 09:55:00", ship)


def test_force_full_and_idempotency(tmp):
    cfg = make_v1(WM)
    run(cfg, at(10, 0), tmp, make_runner([]))
    run(cfg, at(10, 5), tmp, make_runner([]))
    st = run(cfg, at(10, 10), tmp, make_runner([]), force_full=True)
    ship = qstate(st, "ship_tracking")
    check("force_full 本次整窗且原因 full_replay",
          ship["watermark"]["mode"] == "full"
          and ship["watermark"]["reason"] == "full_replay"
          and ship["window_start"] == "2026-12-27 10:10:00"
          and ship["watermark"]["watermark_before"] == epoch(10, 5), ship)
    check("force_full 成功后水位刷新到 now",
          read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 10))
    st = run(cfg, at(10, 15), tmp, make_runner([]))
    check("force_full 下一轮自动恢复增量",
          qstate(st, "ship_tracking")["watermark"]["mode"] == "incremental")

    # 同 run_id 幂等重放/重复周期：duplicate_apply=True 且 status=applied 视为已落账，
    # 水位只推进到窗口截止；同一时刻重复执行不会倒退，也不会破坏状态。
    tmp2 = os.path.join(tmp, "idem")
    os.makedirs(tmp2)
    cfg2 = make_v1({"enabled": True, "overlap_seconds": 600, "full_reconcile_minutes": 60})
    st = run(cfg2, at(10, 0), tmp2, make_runner([], run_id="same-run", duplicate=True))
    ship = qstate(st, "ship_tracking")
    check("同 run_id 幂等重放成功结果（duplicate_apply）",
          ship["results"][0].get("duplicate_apply") is True
          and ship["watermark"]["advanced"] is True)
    wm_first = read_entry(tmp2, "WMWHSE1|ship_tracking")
    check("幂等重放水位=窗口截止", wm_first["watermark_epoch"] == epoch(10, 0))
    # 同 now 重复跑（计划外重复触发）
    st = run(cfg2, at(10, 0), tmp2, make_runner([], run_id="same-run", duplicate=True))
    ship = qstate(st, "ship_tracking")
    check("同 now 重复执行：窗口不倒退（overlap 回放）",
          ship["watermark"]["mode"] == "incremental"
          and ship["window_start"] == "2026-12-30 09:50:00"
          and ship["window_end"] == "2026-12-30 10:00:00", ship)
    entry_same = read_entry(tmp2, "WMWHSE1|ship_tracking")
    check("同 now 重复执行：水位不倒退、last_run_id=同 run",
          entry_same["watermark_epoch"] == epoch(10, 0)
          and entry_same["last_run_id"] == "same-run-WMWHSE1-ship_tracking", entry_same)
    # 下一正常周期
    st = run(cfg2, at(10, 5), tmp2, make_runner([], run_id="next-run"))
    check("重复周期后水位正常推进", read_entry(tmp2, "WMWHSE1|ship_tracking")["watermark_epoch"]
          == epoch(10, 5))
    # 若另一进程已把水位推进到更晚，旧进程迟到的成功提交不倒退（record_success 保护）
    store = watermark.WatermarkStore(os.path.join(tmp2, "watermark_state.json"))
    snapshot = store.read_snapshot()
    entry = snapshot["entries"]["WMWHSE1|ship_tracking"]
    late_plan = {
        "track": True, "key": "WMWHSE1|ship_tracking",
        "warehouse_code": "WMWHSE1", "query_code": "ship_tracking",
        "mode": "incremental", "reason": "incremental",
        "window_start": "2026-12-30 09:20:00", "window_end": "2026-12-30 09:30:00",
        "window_start_epoch": epoch(9, 20), "window_end_epoch": epoch(9, 30),
        "schedule_utc_offset": "+08:00", "fingerprint": entry["fingerprint"],
        "last_full_epoch": entry["last_full_epoch"],
    }
    kept = store.record_success(late_plan, run_ids=["late"])
    check("迟到进程提交旧窗口不倒退水位",
          kept["watermark_epoch"] == epoch(10, 5)
          and read_entry(tmp2, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 5))
    # 状态文件无 .tmp 残留
    leftovers = [n for n in os.listdir(tmp2) if ".tmp" in n]
    check("原子写无临时文件残留", leftovers == [], leftovers)


def test_v2_isolation_and_snapshots(tmp):
    cfg = make_v2(
        {"enabled": True, "overlap_seconds": 600, "full_reconcile_minutes": 60},
        whs=[
            {"code": "WMWHSE1", "enabled": True, "phase": 0,
             "active_start": "00:00", "active_end": "23:59",
             "ship": {"interval_min": 5, "window_days": 3},
             "receipt": {"interval_min": 5, "offset_ticks": 0, "window_days": 5}},
            {"code": "WMWHSE2", "enabled": True, "phase": 0,
             "active_start": "00:00", "active_end": "23:59",
             "ship": {"interval_min": 5, "window_days": 2},
             "receipt": {"interval_min": 5, "offset_ticks": 0, "window_days": 5}},
        ],
    )
    calls = []
    st = run(cfg, at(10, 0), tmp, make_runner(calls), schema_runtime=(RT1, RT2))
    check("v2 多仓首次整窗：两个仓各有独立水位",
          st["status"] == "ok"
          and read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 0)
          and read_entry(tmp, "WMWHSE2|ship_tracking")["watermark_epoch"] == epoch(10, 0), st)
    check("v2 快照类查询不参与水位、始终整窗",
          qstate(st, "box_status")["watermark"]["reason"] == "not_applicable"
          and qstate(st, "box_status")["watermark"]["tracked"] is False
          and "WMWHSE1|box_status" not in read_state(tmp)["entries"]
          and qstate(st, "unreceived_balance")["window_start"] == "2026-12-16 10:00:00")
    # W1 发运失败，W2 正常：仅 W1 发运不推进
    st = run(cfg, at(10, 5), tmp, make_runner([], fail_codes={("WMWHSE1", "ship_tracking")}),
             schema_runtime=(RT1, RT2))
    check("v2 水位按 warehouse|query 隔离：W1 失败不推进、W2 正常推进",
          read_entry(tmp, "WMWHSE1|ship_tracking")["watermark_epoch"] == epoch(10, 0)
          and read_entry(tmp, "WMWHSE2|ship_tracking")["watermark_epoch"] == epoch(10, 5)
          and read_entry(tmp, "WMWHSE1|receipt_putaway")["watermark_epoch"] == epoch(10, 0)
          and st["status"] == "failed", st["status"])
    st = run(cfg, at(10, 10), tmp, make_runner([], fail_codes=set()), schema_runtime=(RT1, RT2))
    ship1 = qstate(st, "ship_tracking", "WMWHSE1")
    ship2 = qstate(st, "ship_tracking", "WMWHSE2")
    check("v2 恢复后 W1 使用旧水位（含 overlap）追赶",
          ship1["watermark"]["mode"] == "incremental"
          and ship1["watermark"]["watermark_before"] == epoch(10, 0)
          and ship1["window_start"] == "2026-12-30 09:50:00", ship1)
    check("v2 不同仓滚动天数各自生效",
          ship2["window_days"] == 2 and ship2["window_start"] == "2026-12-30 09:55:00", ship2)


def test_config_compat_and_cloud(tmp):
    # 配置校验：缺省不写入 watermark 字段；给出则补全默认值
    ql = {"ship_tracking": 10, "receipt_putaway": 10}
    whs = {"WMWHSE1": {"code": "WMWHSE1", "enabled": True}}
    v2_raw = {
        "version": 2, "enabled": True, "schedule_utc_offset": "+08:00",
        "workers": 1, "phase_count": 1,
        "warehouses": [{"code": "WMWHSE1", "enabled": True, "phase": 0,
                        "active_start": "00:00", "active_end": "23:59",
                        "ship": {"interval_min": 5, "window_days": 3},
                        "receipt": {"interval_min": 5, "offset_ticks": 0, "window_days": 5}}],
    }
    clean = scheduler.validate_business_config(v2_raw, query_limits=ql, warehouses=whs)
    check("云端 v2 配置缺 watermark 字段→不写入规范结果、不崩", "watermark" not in clean, clean.keys())
    clean2 = scheduler.validate_business_config(
        dict(v2_raw, watermark={"enabled": True}), query_limits=ql, warehouses=whs)
    check("watermark 只给 enabled 时补全保守默认值",
          clean2["watermark"] == {"enabled": True, "overlap_seconds": 1800,
                                  "full_reconcile_minutes": 30, "full_replay": False,
                                  "queries": None}, clean2.get("watermark"))
    v1_raw = {
        "version": 1, "enabled": True, "warehouse": "WMWHSE1",
        "active_start": "08:00", "active_end": "21:00",
        "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
        "workers": 1, "schedule_utc_offset": "+08:00",
    }
    clean3 = scheduler.validate_business_config(v1_raw, query_limits=ql, warehouses=whs)
    check("云端 v1 配置缺 watermark 字段→不写入规范结果", "watermark" not in clean3)
    for name, bad in (
        ("overlap 0", {"enabled": True, "overlap_seconds": 0}),
        ("enabled 非布尔", {"enabled": "yes"}),
        ("未知字段", {"enabled": True, "foo": 1}),
        ("未知查询", {"enabled": True, "queries": ["nope"]}),
        ("对账负数", {"enabled": True, "full_reconcile_minutes": -1}),
    ):
        try:
            scheduler.validate_business_config(dict(v2_raw, watermark=bad),
                                               query_limits=ql, warehouses=whs)
            check("拒绝非法 watermark 配置：" + name, False)
        except scheduler.SchedulerError:
            check("拒绝非法 watermark 配置：" + name, True)

    # 本地云端启动配置：watermark 可选并可携带
    boot = {"config_source": "cloud", "cloud_base_url": "http://example.invalid", "timeout": 10.0}
    clean_boot = scheduler.validate_cloud_bootstrap(boot)
    check("云端启动配置缺 watermark 字段→不写入、不崩", "watermark" not in clean_boot, clean_boot)
    boot_wm = dict(boot, watermark={"enabled": True, "overlap_seconds": 600,
                                    "full_reconcile_minutes": 60})
    clean_boot2 = scheduler.validate_cloud_bootstrap(boot_wm)
    check("云端启动配置可携带 watermark 并规范化",
          clean_boot2["watermark"]["enabled"] is True
          and clean_boot2["watermark"]["overlap_seconds"] == 600, clean_boot2)

    class FakeClient:
        def __init__(self, payload):
            self.payload = payload

        def get_scheduler_runtime(self):
            return self.payload

    remote_payload = {
        "revision": 7, "updated_at": "2026-12-30 09:00:00", "updated_by": "admin",
        "config": v1_raw,
        "warehouse": {"code": "WMWHSE1", "name": "广州仓", "schema": "wmswh1", "ds_id": 5},
    }
    remote = scheduler.fetch_runtime_config(boot, client=FakeClient(remote_payload))
    check("云端 scheduler-runtime 缺 watermark 字段→拉取成功且不新增字段",
          "watermark" not in remote["config"] and remote["revision"] == 7)
    # 用缺字段的云端配置执行：默认关闭 → 整窗且不写状态
    t1 = os.path.join(tmp, "cloud_off")
    os.makedirs(t1)
    remote_cfg = dict(remote["config"], cloud_base_url=boot["cloud_base_url"])
    st = run(remote_cfg, at(10, 0), t1, make_runner([]))
    check("云端配置缺字段执行→默认关闭、整窗、不建状态文件",
          qstate(st, "ship_tracking")["window_start"] == "2026-12-27 10:00:00"
          and not os.path.exists(os.path.join(t1, "watermark_state.json")))
    # 同一云端配置 + 本机 bootstrap watermark → 合并生效
    remote2 = scheduler.fetch_runtime_config(
        scheduler.validate_cloud_bootstrap(boot_wm), client=FakeClient(remote_payload))
    check("本机 bootstrap watermark 合并进云端配置",
          remote2["config"]["watermark"]["enabled"] is True
          and remote2["config"]["watermark"]["overlap_seconds"] == 600)
    t2 = os.path.join(tmp, "cloud_on")
    os.makedirs(t2)
    remote_cfg2 = dict(remote2["config"], cloud_base_url=boot["cloud_base_url"])
    st = run(remote_cfg2, at(10, 0), t2, make_runner([]))
    st2 = run(remote_cfg2, at(10, 5), t2, make_runner([]))
    ship = qstate(st2, "ship_tracking")
    check("bootstrap 启用后云端配置增量生效",
          qstate(st, "ship_tracking")["watermark"]["reason"] == "first_run"
          and ship["watermark"]["mode"] == "incremental"
          and ship["window_start"] == "2026-12-30 09:50:00", ship)
    # 云端 payload 自带 watermark 且本机未配置 → 沿用云端
    payload_wm = dict(remote_payload, config=dict(v1_raw, watermark={"enabled": True}))
    remote3 = scheduler.fetch_runtime_config(boot, client=FakeClient(payload_wm))
    check("云端 payload 自带 watermark 时保留",
          remote3["config"]["watermark"]["enabled"] is True)
    # 云端非法 watermark → RemoteConfigInvalid
    payload_bad = dict(remote_payload, config=dict(v1_raw, watermark={"overlap_seconds": 0}))
    try:
        scheduler.fetch_runtime_config(boot, client=FakeClient(payload_bad))
        check("云端非法 watermark 被拒", False)
    except scheduler.RemoteConfigInvalid:
        check("云端非法 watermark 被拒", True)


def test_cli_check_and_parser(tmp):
    cfg = make_v1(WM)
    state_path = os.path.join(tmp, "cli", "watermark_state.json")
    os.makedirs(os.path.dirname(state_path))
    # 先产生一条水位
    run(cfg, at(10, 0), os.path.dirname(state_path), make_runner([]))
    kwargs = {
        "config": os.path.join(tmp, "scheduler.json"),
        "verbose": False, "legacy": False, "full_replay": False,
    }
    args = argparse.Namespace(**kwargs)
    orig_resolve = scheduler.resolve_execution_plan
    orig_default = watermark.default_state_path
    scheduler.resolve_execution_plan = lambda config_path=None, cloud_factory=None: {
        "config": cfg, "warehouse": RT1, "warehouses": [], "config_source": "local",
        "revision": None, "updated_at": None, "updated_by": None,
    }
    watermark.default_state_path = lambda anchor=None: state_path
    try:
        buf = io.StringIO()
        fixed_now = datetime.datetime(2026, 12, 30, 10, 5, tzinfo=TZ)
        orig_normalize = scheduler.normalize_now
        scheduler.normalize_now = lambda now=None: fixed_now
        try:
            with contextlib.redirect_stdout(buf):
                rc = scheduler._cmd_check(args)
        finally:
            scheduler.normalize_now = orig_normalize
        payload = json.loads(buf.getvalue())
        check("check 命令只读显示水位计划",
              rc == 0 and payload["watermark"]["enabled"] is True
              and payload["watermark"]["plans_if_run_now"]["ship_tracking"]["mode"] == "incremental"
              and payload["effective_windows_if_run_now"]["ship_tracking"]["window_start"]
              == "2026-12-30 09:50:00", payload.get("watermark"))
        args.full_replay = True
        buf = io.StringIO()
        orig_normalize = scheduler.normalize_now
        scheduler.normalize_now = lambda now=None: fixed_now
        try:
            with contextlib.redirect_stdout(buf):
                scheduler._cmd_check(args)
        finally:
            scheduler.normalize_now = orig_normalize
        payload = json.loads(buf.getvalue())
        check("check --full 显示整窗重放计划且不改状态",
              payload["watermark"]["plans_if_run_now"]["ship_tracking"]["mode"] == "full"
              and payload["watermark"]["plans_if_run_now"]["ship_tracking"]["reason"] == "full_replay"
              and payload["effective_windows_if_run_now"]["ship_tracking"]["window_start"]
              == "2026-12-27 10:05:00"
              and read_entry(os.path.dirname(state_path), "WMWHSE1|ship_tracking")["watermark_epoch"]
              == epoch(10, 0), payload["watermark"])
    finally:
        scheduler.resolve_execution_plan = orig_resolve
        watermark.default_state_path = orig_default

    parsed = scheduler.build_parser().parse_args(["run", "--full"])
    check("run --full 解析为 full_replay", parsed.full_replay is True)
    parsed = scheduler.build_parser().parse_args(["check"])
    check("check 默认 full_replay=False", parsed.full_replay is False)

    # 损坏状态时 check 能报告 state_error 而非崩溃
    with open(state_path, "w", encoding="utf-8") as fh:
        fh.write("broken")
    watermark.default_state_path = lambda anchor=None: state_path
    scheduler.resolve_execution_plan = lambda config_path=None, cloud_factory=None: {
        "config": cfg, "warehouse": RT1, "warehouses": [], "config_source": "local",
        "revision": None, "updated_at": None, "updated_by": None,
    }
    try:
        args.full_replay = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scheduler._cmd_check(args)
        payload = json.loads(buf.getvalue())
        check("check 对损坏状态报告 state_error 并回退整窗",
              payload["watermark"]["state_error"]
              and payload["watermark"]["plans_if_run_now"]["ship_tracking"]["reason"] == "state_corrupt")
    finally:
        scheduler.resolve_execution_plan = orig_resolve
        watermark.default_state_path = orig_default


def main():
    tmp = tempfile.mkdtemp(prefix="dm_watermark_test_")
    try:
        for name, fn in (
            ("first", test_first_run_and_advance),
            ("fail", test_failure_does_not_advance),
            ("overlap", test_overlap_and_late_data),
            ("corrupt", test_clock_rollback_future_corrupt),
            ("isolation", test_config_query_isolation),
            ("force", test_force_full_and_idempotency),
            ("v2", test_v2_isolation_and_snapshots),
            ("compat", test_config_compat_and_cloud),
            ("cli", test_cli_check_and_parser),
        ):
            sub = os.path.join(tmp, name)
            os.makedirs(sub)
            try:
                fn(sub)
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                check("段 %s 未抛异常" % name, False, "%s: %s" % (type(exc).__name__, exc))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
    for item in FAILURES:
        print("  - " + item)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
