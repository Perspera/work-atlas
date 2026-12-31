# -*- coding: utf-8 -*-
"""fetch_runtime_config / resolve_execution_plan 对 v1/v2 云端运行配置的校验单测（伪客户端，不联网）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tools.dm_sync import scheduler  # noqa: E402
from tools.dm_sync.cloud_client import CloudClient  # noqa: E402

BOOT = {"cloud_base_url": "http://example.invalid", "timeout": 1.0}


def rt(code, ds_id):
    return {"code": code, "schema": "wmswh" + code[-1], "name": code, "ds_id": ds_id,
            "enabled": True, "ds_name": "demo", "queries": {}}


def v2_cfg():
    return {"version": 2, "enabled": True, "schedule_utc_offset": "+08:00", "workers": 2, "phase_count": 8,
            "warehouses": [
                {"code": "WMWHSE1", "enabled": True, "phase": 0, "active_start": "08:05", "active_end": "20:55",
                 "ship": {"interval_min": 5, "window_days": 3}, "receipt": {"interval_min": 20, "offset_ticks": 1, "window_days": 5}},
                {"code": "WMWHSE2", "enabled": True, "phase": 1, "active_start": "08:05", "active_end": "20:55",
                 "ship": {"interval_min": 15, "window_days": 3}, "receipt": {"interval_min": 20, "offset_ticks": 0, "window_days": 5}}]}


def payload_v2():
    return {"revision": 7, "updated_at": "2026-12-30T01:00:00+08:00", "updated_by": "tester",
            "config": v2_cfg(), "warehouses": [rt("WMWHSE1", 101), rt("WMWHSE2", 102)]}


class FakeCloud:
    def __init__(self, payload):
        self.payload = payload

    def get_scheduler_runtime(self):
        return self.payload


def fetch(payload):
    return scheduler.fetch_runtime_config(BOOT, cloud_factory=lambda base_url: FakeCloud(payload))


def rejected(payload, word):
    try:
        fetch(payload)
    except scheduler.RemoteConfigInvalid as exc:
        assert word in str(exc), "期望 %r，实际 %r" % (word, str(exc))
        return
    raise AssertionError("应被拒绝：" + word)


def main():
    remote = fetch(payload_v2())
    assert remote["revision"] == 7 and remote["updated_by"] == "tester"
    assert [w["code"] for w in remote["warehouses"]] == ["WMWHSE1", "WMWHSE2"]
    assert remote["warehouse"]["code"] == "WMWHSE1"
    assert remote["config"]["version"] == 2 and len(remote["config"]["warehouses"]) == 2
    assert remote["config"]["cloud_base_url"] == BOOT["cloud_base_url"]

    p = payload_v2(); p["warehouses"] = p["warehouses"][:1]; rejected(p, "未知仓库")
    p = payload_v2(); p["config"]["warehouses"] = p["config"]["warehouses"][:1]; rejected(p, "不一致")
    p = payload_v2(); p.pop("warehouses"); rejected(p, "warehouses")
    p = payload_v2(); p["warehouses"].append(rt("WMWHSE1", 109)); rejected(p, "重复")
    p = payload_v2(); p["warehouses"][1]["ds_id"] = 0; rejected(p, "ds_id")
    p = payload_v2(); p["revision"] = 0; rejected(p, "revision")
    p = payload_v2(); p["warehouses"] = {"a": 1}; rejected(p, "warehouses")

    # v1 保持兼容：payload.warehouse 单对象
    v1 = {"version": 1, "enabled": True, "warehouse": "WMWHSE1", "active_start": "08:05", "active_end": "20:55",
          "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5}, "workers": 2, "schedule_utc_offset": "+08:00"}
    out = fetch({"revision": 3, "updated_at": "2026-12-30T00:00:00+08:00", "updated_by": None,
                 "config": v1, "warehouse": rt("WMWHSE1", 101)})
    assert out["warehouse"]["code"] == "WMWHSE1" and out["config"]["version"] == 1
    assert out["warehouses"][0]["code"] == "WMWHSE1"
    print("PASSED test_m3_runtime_config")


if __name__ == "__main__":
    main()
