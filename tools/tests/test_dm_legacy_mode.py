# -*- coding: utf-8 -*-
"""旧后端单机兼容模式测试：不注册节点、不申请租约，仍使用本地 DataDrive 档案。"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[2])
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from tools.dm_sync import scheduler  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def remote_payload():
    return {
        "revision": 9,
        "updated_at": "2026-12-28 17:00:00",
        "updated_by": "管理员",
        "warehouse": {"code": "WMWHSE1", "name": "测试仓", "schema": "wmwhse1", "ds_id": 5},
        "config": {
            "version": 1, "enabled": True, "warehouse": "WMWHSE1",
            "active_start": "00:00", "active_end": "23:59",
            "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
            "workers": 1, "schedule_utc_offset": "+08:00",
        },
    }


class NodeCapableFakeCloud:
    def __init__(self, calls):
        self.calls = calls
        self.timeout = 10.0
        self.lease_token = None

    def get_scheduler_runtime(self):
        self.calls.append("get_scheduler_runtime")
        return remote_payload()

    def claim_lease(self, payload, timeout=None):
        self.calls.append("claim_lease")
        raise AssertionError("旧后端兼容模式不应申请租约")

    def renew_lease(self, lease_token, config_revision, timeout=None):
        self.calls.append("renew_lease")
        raise AssertionError("旧后端兼容模式不应续租")


class FakeRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        code = kwargs["query_codes"][0]
        return {
            "summary": {"tasks": 1, "ok": 1, "failed": 0},
            "tasks": [{"query_code": code, "status": "applied", "run_id": "run-" + code}],
        }


class ProfileStub:
    id = "liudong"
    token = "not-a-real-token"

    def observable(self):
        return {"id": self.id, "label": "测试员工", "mcp_host": "example.invalid", "mode": "profile"}


def main():
    parser = scheduler.build_parser()
    check_args_ok = parser.parse_args(["check", "--legacy"]).legacy is True
    run_args_ok = parser.parse_args(["run", "--legacy"]).legacy is True
    check("CLI check/run 接受 --legacy", check_args_ok and run_args_ok)

    tmp = Path(tempfile.mkdtemp(prefix="dm_legacy_mode_"))
    try:
        cfg_path = tmp / "scheduler.json"
        cfg_path.write_text(json.dumps({
            "config_source": "cloud",
            "cloud_base_url": "http://example.invalid:18081",
            "timeout": 10.0,
        }), encoding="utf-8")
        now = dt.datetime(2026, 12, 28, 16, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        calls = []
        runner = FakeRunner()
        state_path = tmp / "last.json"
        lock_path = tmp / "scheduler.lock"
        state = scheduler.run_scheduled(
            str(cfg_path), now=now, runner_fn=runner,
            cloud_factory=lambda **kwargs: NodeCapableFakeCloud(calls),
            logger=scheduler.get_logger("dm-legacy-mode-test"),
            lock_path=str(lock_path), state_path=str(state_path),
            profile_resolver=lambda: ProfileStub(), legacy=True,
        )
        check("legacy 模式正常完成两条查询",
              state["status"] == "ok" and len(runner.calls) == 2, state)
        check("legacy 模式只读数，不注册节点/不申请租约",
              calls == ["get_scheduler_runtime"],
              calls)
        check("legacy 模式状态下发并保留员工档案",
              state["datadrive_profile"]["id"] == "liudong"
              and runner.calls[0]["datadrive_profile"] is not None
              and runner.calls[0]["datadrive_profile"].token == "not-a-real-token",
              state.get("datadrive_profile"))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
