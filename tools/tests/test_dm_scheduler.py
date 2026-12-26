# -*- coding: utf-8 -*-
"""dm_sync 定时调度器单测：配置校验、时间段、分查询滚动窗口、锁与状态落盘（全离线）。"""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from tools.dm_sync import scheduler  # noqa: E402

FAILS = []
UTC = dt.timezone.utc
JST = dt.timezone(dt.timedelta(hours=9))
LEGACY_RAW = {
    "version": 1,
    "enabled": True,
    "warehouse": "WMWHSE1",
    "active_start": "08:05",
    "active_end": "20:05",
    "schedule_utc_offset": "+09:00",
    "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
    "workers": 1,
    "cloud_base_url": "http://8.163.57.96:18081",
}


def jst_text(value):
    return value.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def expect_error(name, fn):
    try:
        fn()
    except scheduler.SchedulerError as exc:
        check(name, True, str(exc))
    except Exception as exc:  # noqa: BLE001
        check(name, False, "抛出非 SchedulerError：%r" % (exc,))
    else:
        check(name, False, "未抛错")


class FakeRunner:
    def __init__(self, fail_queries=(), raise_queries=()):
        self.calls = []
        self.fail_queries = set(fail_queries)
        self.raise_queries = set(raise_queries)

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        code = kwargs["query_codes"][0]
        if code in self.raise_queries:
            raise RuntimeError("boom " + code)
        failed = 1 if code in self.fail_queries else 0
        status = "failed" if failed else "applied"
        return {
            "summary": {"tasks": 1, "ok": 1 - failed, "failed": failed},
            "tasks": [{
                "query_code": code,
                "warehouse_code": kwargs["warehouse_codes"][0],
                "status": status,
                "run_id": "dm-" + code,
                "expected_rows": 12,
                "duration_ms": 3,
                "apply_counts": {"inserted": 1, "updated": 2},
                **({"error": "boom"} if failed else {}),
            }],
        }


def fake_cloud_factory(calls=None):
    def factory(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return object()
    return factory


def write_config(tmp, **overrides):
    raw = dict(LEGACY_RAW)
    raw.update(overrides)
    path = os.path.join(tmp, "scheduler.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(raw, fh, ensure_ascii=False)
    return path


def remote_payload(**overrides):
    cfg = {
        "version": 1, "enabled": True, "warehouse": "WMWHSE1",
        "active_start": "00:00", "active_end": "23:59",
        "rolling_days": {"ship_tracking": 2, "receipt_putaway": 4},
        "workers": 2, "schedule_utc_offset": "+08:00",
    }
    warehouse = {"code": "WMWHSE1", "name": "测试仓", "schema": "wmwhse1", "ds_id": 5}
    cfg.update(overrides.pop("config", {}))
    warehouse.update(overrides.pop("warehouse", {}))
    payload = {
        "revision": 7, "updated_at": "2026-12-26 13:00:00", "updated_by": "管理员",
        "config": cfg, "warehouse": warehouse,
    }
    payload.update(overrides)
    return payload


class FakeRuntimeCloud:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error

    def get_scheduler_runtime(self):
        if self.error:
            raise self.error
        return self.payload


def remote_factory(payload=None, error=None, calls=None):
    def factory(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return FakeRuntimeCloud(payload, error)
    return factory


def main():
    print("== 调度配置 ==")
    raw_default = json.loads(scheduler.DEFAULT_CONFIG_FILE.read_text(encoding="utf-8"))
    check("默认配置改为从云端拉取", raw_default.get("config_source") == "cloud", raw_default)
    check("启动配置只含云端引导字段",
          not (set(raw_default) - {"config_source", "cloud_base_url", "timeout"}), raw_default)
    bootstrap = scheduler.load_startup_config()
    check("启动配置读取超时", bootstrap == {
        "config_source": "cloud", "cloud_base_url": "http://8.163.57.96:18081", "timeout": 10.0,
    }, bootstrap)
    cfg = scheduler.validate_config(LEGACY_RAW)
    check("默认配置已启用", cfg["enabled"] is True)
    check("默认仓库 WMWHSE1", cfg["warehouse"] == "WMWHSE1", cfg["warehouse"])
    check("默认运行时间段 08:05–20:05", (cfg["active_start"], cfg["active_end"]) == ("08:05", "20:05"))
    check("默认滚动天数：发运 3 天、入库 5 天",
          cfg["rolling_days"] == {"ship_tracking": 3, "receipt_putaway": 5}, cfg["rolling_days"])
    check("默认 workers=1", cfg["workers"] == 1)
    check("默认云端地址指向线上端口", cfg["cloud_base_url"] == "http://8.163.57.96:18081")
    check("默认运行时间段按日本时间 +09:00", cfg["schedule_utc_offset"] == "+09:00", cfg.get("schedule_utc_offset"))

    raw = dict(LEGACY_RAW)
    bad_cases = [
        ("rolling_days 非正整数", {"rolling_days": {"ship_tracking": 0}}),
        ("rolling_days 超过 max_window_days", {"rolling_days": {"ship_tracking": 11}}),
        ("rolling_days 含未知查询", {"rolling_days": {"ship_tracking": 3, "nope": 1}}),
        ("rolling_days 布尔值", {"rolling_days": {"ship_tracking": True}}),
        ("rolling_days 空对象", {"rolling_days": {}}),
        ("active_start 非法", {"active_start": "8:05"}),
        ("active_end 非法", {"active_end": "24:00"}),
        ("起止相同", {"active_start": "08:00", "active_end": "08:00"}),
        ("enabled 非布尔", {"enabled": "true"}),
        ("未知字段", {"interval_minutes": 5}),
        ("workers 越界", {"workers": 5}),
        ("未知仓库", {"warehouse": "WMWHSE999"}),
        ("cloud_base_url 非法", {"cloud_base_url": "ftp://x"}),
        ("schedule_utc_offset 非法", {"schedule_utc_offset": "+9:00"}),
        ("schedule_utc_offset 用 IANA 名称", {"schedule_utc_offset": "Asia/Tokyo"}),
        ("schedule_utc_offset 越界", {"schedule_utc_offset": "+24:00"}),
        ("version 非 1", {"version": 2}),
    ]
    for name, overrides in bad_cases:
        changed = dict(raw)
        changed.update(overrides)
        expect_error("拒绝配置：" + name, lambda changed=changed: scheduler.validate_config(changed))

    print("== 云端配置拉取与运行 ==")
    bootstrap_errors = [
        ("缺少 config_source", {"cloud_base_url": "http://x"}),
        ("未知 config_source", {"config_source": "db", "cloud_base_url": "http://x"}),
        ("云端引导夹带业务字段", {**bootstrap, "workers": 2}),
        ("缺失云端地址", {"config_source": "cloud"}),
        ("超时非数字", {**bootstrap, "timeout": "10"}),
        ("超时为 0", {**bootstrap, "timeout": 0}),
        ("超时为布尔", {**bootstrap, "timeout": True}),
    ]
    for name, raw_bad in bootstrap_errors:
        expect_error("拒绝云端启动配置：" + name, lambda raw_bad=raw_bad: scheduler.validate_cloud_bootstrap(raw_bad))
    check("启动配置判定忽略旧本地完整配置",
          scheduler.load_startup_config.__name__ == "load_startup_config" and not any(
              k in bootstrap for k in ("enabled", "workers", "rolling_days")))
    payload = remote_payload()
    runtime = scheduler.fetch_runtime_config(bootstrap, cloud_factory=remote_factory(payload))
    check("云端业务配置覆盖本地", runtime["config"]["workers"] == 2
          and runtime["config"]["rolling_days"]["ship_tracking"] == 2, runtime["config"])
    check("云端运行配置带版本与仓库定义", runtime["revision"] == 7
          and runtime["warehouse"]["schema"] == "wmwhse1" and runtime["updated_by"] == "管理员", runtime)
    check("云端地址仍由本机启动配置提供",
          runtime["config"]["cloud_base_url"] == "http://8.163.57.96:18081", runtime["config"])
    for name, bad in [
        ("revision 非正整数", remote_payload(revision=0)),
        ("updated_at 缺失", remote_payload(updated_at=None)),
        ("仓库定义编码不一致", remote_payload(warehouse={"code": "OTHER"})),
        ("仓库定义缺失", {k: v for k, v in payload.items() if k != "warehouse"}),
    ]:
        try:
            scheduler.fetch_runtime_config(bootstrap, cloud_factory=remote_factory(bad))
        except scheduler.RemoteConfigInvalid as exc:
            check("拒绝非法云端配置：" + name, True, str(exc))
        else:
            check("拒绝非法云端配置：" + name, False, "未抛错")
    try:
        scheduler.fetch_runtime_config(bootstrap, cloud_factory=remote_factory(error=RuntimeError("网络断开")))
    except scheduler.RemoteConfigError as exc:
        check("云端不可达抛 RemoteConfigError", "网络断开" in str(exc))
    else:
        check("云端不可达抛 RemoteConfigError", False)

    tmp_remote = tempfile.mkdtemp(prefix="dm_scheduler_remote_")
    try:
        remote_path = os.path.join(tmp_remote, "scheduler.json")
        with open(remote_path, "w", encoding="utf-8") as fh:
            json.dump(bootstrap, fh)
        now_remote = dt.datetime(2026, 12, 26, 5, 0, 0, tzinfo=UTC)  # 北京时间 13:00
        factory_calls = []
        remote_runner = FakeRunner()
        remote_state = scheduler.run_scheduled(
            remote_path, now=now_remote, runner_fn=remote_runner,
            cloud_factory=remote_factory(payload, calls=factory_calls),
            lock_path=os.path.join(tmp_remote, "lock"), state_path=os.path.join(tmp_remote, "state.json"),
        )
        check("run 从云端拉取并成功执行", remote_state["status"] == "ok"
              and remote_state["config_source"] == "cloud" and remote_state["config_revision"] == 7, remote_state)
        check("运行时采用云端时区与并发", remote_state["schedule_now"] == "2026-12-26 13:00:00"
              and all(call["workers"] == 2 for call in remote_runner.calls), remote_state)
        check("runner 收到云端仓库定义而非本机 warehouse 文件",
              all(call["warehouse_definitions"][0]["schema"] == "wmwhse1"
                  for call in remote_runner.calls), remote_runner.calls[0] if remote_runner.calls else None)
        check("拉配置与上传共用同一云端地址", len(factory_calls) == 2
              and all(call["base_url"] == "http://8.163.57.96:18081" for call in factory_calls), factory_calls)

        no_runner = FakeRunner()
        unavailable = scheduler.run_scheduled(
            remote_path, now=now_remote, runner_fn=no_runner,
            cloud_factory=remote_factory(error=RuntimeError("503")),
            lock_path=os.path.join(tmp_remote, "lock"), state_path=os.path.join(tmp_remote, "state.json"),
        )
        check("云端不可达不运行并记录 config_unavailable",
              unavailable["status"] == "config_unavailable" and not no_runner.calls
              and "503" in (unavailable.get("error") or ""), unavailable)
        check("云端不可达状态已落盘",
              json.load(open(os.path.join(tmp_remote, "state.json"), encoding="utf-8"))["status"] == "config_unavailable")
        invalid_runner = FakeRunner()
        invalid = scheduler.run_scheduled(
            remote_path, now=now_remote, runner_fn=invalid_runner,
            cloud_factory=remote_factory(remote_payload(revision=0)),
            lock_path=os.path.join(tmp_remote, "lock"), state_path=os.path.join(tmp_remote, "state.json"),
        )
        check("云端配置非法不运行并记录 config_invalid",
              invalid["status"] == "config_invalid" and not invalid_runner.calls, invalid)
    finally:
        shutil.rmtree(tmp_remote, ignore_errors=True)

    print("== 运行时间段 ==")
    def at(hhmm):
        hh, mm = [int(x) for x in hhmm.split(":")]
        return dt.datetime(2026, 12, 26, hh, mm, 0)

    check("08:04 不在时间段", not scheduler.in_active_window(at("08:04"), "08:05", "20:05"))
    check("08:05 包含起点", scheduler.in_active_window(at("08:05"), "08:05", "20:05"))
    check("12:00 在时间段", scheduler.in_active_window(at("12:00"), "08:05", "20:05"))
    check("20:05 包含终点", scheduler.in_active_window(at("20:05"), "08:05", "20:05"))
    check("20:06 不在时间段", not scheduler.in_active_window(at("20:06"), "08:05", "20:05"))
    check("跨夜 23:00 在时间段", scheduler.in_active_window(at("23:00"), "22:00", "06:00"))
    check("跨夜 05:59 在时间段", scheduler.in_active_window(at("05:59"), "22:00", "06:00"))
    check("跨夜 06:00 包含终点", scheduler.in_active_window(at("06:00"), "22:00", "06:00"))
    check("跨夜 06:01 不在时间段", not scheduler.in_active_window(at("06:01"), "22:00", "06:00"))
    check("跨夜 12:00 不在时间段", not scheduler.in_active_window(at("12:00"), "22:00", "06:00"))

    tmp = tempfile.mkdtemp(prefix="dm_scheduler_test_")
    try:
        print("== 一次调度执行（模拟 runner） ==")
        now = dt.datetime(2026, 12, 26, 3, 0, 0, tzinfo=UTC)  # JST 12:00
        lock_path = os.path.join(tmp, "scheduler.lock")
        state_path = os.path.join(tmp, "scheduler_last.json")
        fake = FakeRunner()
        clouds = []
        state = scheduler.execute_scheduled(
            cfg, now=now, runner_fn=fake, cloud_factory=fake_cloud_factory(clouds),
            lock_path=lock_path, state_path=state_path,
        )
        check("执行状态 ok", state["status"] == "ok", state)
        check("运行时间段按 +09:00 判定为在窗内",
              state["schedule_now"] == "2026-12-26 12:00:00" and state["active_now"] is True, state)
        check("按配置顺序逐查询调用 2 次", [c["query_codes"][0] for c in fake.calls] == ["ship_tracking", "receipt_putaway"],
              [c["query_codes"] for c in fake.calls])
        ship_call, receipt_call = fake.calls
        check("发运窗口为运行时间段时区 3 天 [now-3d, now]",
              (ship_call["window_start"], ship_call["window_end"]) ==
              (jst_text(now - dt.timedelta(days=3)), jst_text(now)),
              (ship_call["window_start"], ship_call["window_end"]))
        check("入库窗口为运行时间段时区 5 天 [now-5d, now]",
              (receipt_call["window_start"], receipt_call["window_end"]) ==
              (jst_text(now - dt.timedelta(days=5)), jst_text(now)),
              (receipt_call["window_start"], receipt_call["window_end"]))
        check("每次调用只带 1 个仓库、workers=1、apply=True",
              all(c["warehouse_codes"] == ["WMWHSE1"] and c["workers"] == 1 and c["apply"] is True for c in fake.calls))
        check("每次调用把本次窗口时区传给 runner，随批次一起上报",
              all(c.get("schedule_utc_offset") == "+09:00" for c in fake.calls),
              [c.get("schedule_utc_offset") for c in fake.calls])
        check("云端地址取自配置", clouds == [{"base_url": "http://8.163.57.96:18081"}], clouds)
        check("两次查询复用同一个云端客户端对象", ship_call["cloud"] is receipt_call["cloud"])
        check("状态文件已写入", os.path.isfile(state_path))
        saved = json.load(open(state_path, encoding="utf-8"))
        check("状态文件含两条查询与窗口", len(saved["queries"]) == 2 and saved["queries"][1]["window_days"] == 5, saved)
        check("状态文件含 run_id 与落账计数", saved["queries"][0]["results"][0]["run_id"] == "dm-ship_tracking")
        check("执行后锁已释放", scheduler.SchedulerLock(lock_path).acquire())

        fake2 = FakeRunner()
        disabled_cfg = dict(cfg, enabled=False)
        s = scheduler.execute_scheduled(disabled_cfg, now=now, runner_fn=fake2, cloud_factory=fake_cloud_factory(),
                                        lock_path=lock_path, state_path=state_path)
        check("enabled=false 不运行", s["status"] == "disabled" and not fake2.calls)

        fake3 = FakeRunner()
        s = scheduler.execute_scheduled(cfg, now=dt.datetime(2026, 12, 26, 8, 4, 0, tzinfo=JST), runner_fn=fake3,
                                        cloud_factory=fake_cloud_factory(), lock_path=lock_path, state_path=state_path)
        check("时间段外不运行", s["status"] == "outside_active_window" and not fake3.calls, s)
        boundary = dt.datetime(2026, 12, 26, 0, 4, 0, tzinfo=UTC)  # JST 09:04 / CST 08:04
        s = scheduler.execute_scheduled(cfg, now=boundary, runner_fn=FakeRunner(),
                                        cloud_factory=fake_cloud_factory(), lock_path=lock_path, state_path=state_path)
        check("同一时刻按 +09:00 为 09:04 在窗内",
              s["status"] == "ok" and s["schedule_now"] == "2026-12-26 09:04:00", s)
        cfg_plus8 = dict(cfg, schedule_utc_offset="+08:00")
        fake8 = FakeRunner()
        s = scheduler.execute_scheduled(cfg_plus8, now=boundary, runner_fn=fake8,
                                        cloud_factory=fake_cloud_factory(), lock_path=lock_path, state_path=state_path)
        check("同一时刻按 +08:00 为 08:04 在窗外",
              s["status"] == "outside_active_window" and s["schedule_now"] == "2026-12-26 08:04:00"
              and not fake8.calls, s)
        cfg_plus8_all_day = dict(cfg_plus8, active_start="00:00", active_end="23:59")
        fake9 = FakeRunner()
        s = scheduler.execute_scheduled(cfg_plus8_all_day, now=boundary, runner_fn=fake9,
                                        cloud_factory=fake_cloud_factory(), lock_path=lock_path, state_path=state_path)
        check("窗口截止随运行时间段时区（+08:00 为 08:04，而非 +09:00 的 09:04）",
              s["status"] == "ok" and fake9.calls[0]["window_end"] == "2026-12-26 08:04:00"
              and fake9.calls[0]["window_start"] == "2026-12-23 08:04:00", fake9.calls[0] if fake9.calls else s)

        held = scheduler.SchedulerLock(lock_path)
        check("测试先占住执行锁", held.acquire())
        try:
            fake4 = FakeRunner()
            s = scheduler.execute_scheduled(cfg, now=now, runner_fn=fake4, cloud_factory=fake_cloud_factory(),
                                            lock_path=lock_path, state_path=state_path)
            check("已有实例运行时跳过", s["status"] == "already_running" and not fake4.calls, s)
        finally:
            held.release()

        print("== 失败与继续执行 ==")
        fake5 = FakeRunner(fail_queries={"ship_tracking"})
        s = scheduler.execute_scheduled(cfg, now=now, runner_fn=fake5, cloud_factory=fake_cloud_factory(),
                                        lock_path=lock_path, state_path=state_path)
        check("一条失败时整体 failed", s["status"] == "failed" and s["queries"][0]["status"] == "failed", s)
        check("前一条失败仍继续执行后一条", [c["query_codes"][0] for c in fake5.calls] == ["ship_tracking", "receipt_putaway"])
        check("后一条成功记录 ok", s["queries"][1]["status"] == "ok")
        check("失败后锁仍释放", scheduler.SchedulerLock(lock_path).acquire())

        fake6 = FakeRunner(raise_queries={"ship_tracking"})
        s = scheduler.execute_scheduled(cfg, now=now, runner_fn=fake6, cloud_factory=fake_cloud_factory(),
                                        lock_path=lock_path, state_path=state_path)
        check("runner 抛异常时记录错误并继续",
              s["status"] == "failed" and "boom ship_tracking" in (s["queries"][0]["error"] or "")
              and len(fake6.calls) == 2, s["queries"][0])

        def broken_cloud(**kwargs):
            raise RuntimeError("no token")
        fake7 = FakeRunner()
        s = scheduler.execute_scheduled(cfg, now=now, runner_fn=fake7, cloud_factory=broken_cloud,
                                        lock_path=lock_path, state_path=state_path)
        check("云端客户端初始化失败时不调用 runner",
              s["status"] == "failed" and not fake7.calls and "no token" in (s["error"] or ""), s)

        print("== CLI check ==")
        cfg_path = write_config(tmp, active_start="00:00", active_end="23:59")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = scheduler.main(["check", "--config", cfg_path])
        payload = json.loads(out.getvalue())
        check("check 退出码 0 且输出有效", rc == 0 and payload["rolling_days"] == cfg["rolling_days"], payload)
        check("check 给出两条生效窗口", len(payload["effective_windows_if_run_now"]) == 2)
        check("check 同时给出本机时间与运行时间段时区",
              payload["schedule_utc_offset"] == "+09:00" and "machine_now" in payload
              and "schedule_now" in payload, payload)
        check("check 生效窗口使用运行时间段时区",
              all(w["window_end"] == payload["schedule_now"] for w in payload["effective_windows_if_run_now"].values()),
              payload["effective_windows_if_run_now"])

        print("== 外置文件锁重复启动（子进程） ==")
        held = scheduler.SchedulerLock(os.path.join(tmp, "child.lock"))
        check("父进程占锁", held.acquire())
        try:
            import subprocess
            script = (
                "import sys; sys.path.insert(0, %r); "
                "from tools.dm_sync.scheduler import SchedulerLock; "
                "l = SchedulerLock(%r); print('ACQUIRED' if l.acquire() else 'BLOCKED'); l.release()"
            ) % (BASE, os.path.join(tmp, "child.lock"))
            proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
            check("另一进程无法重复获得锁", "BLOCKED" in proc.stdout, proc.stdout + proc.stderr)
        finally:
            held.release()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
