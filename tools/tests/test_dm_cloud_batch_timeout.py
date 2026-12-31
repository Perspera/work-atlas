# -*- coding: utf-8 -*-
"""云端 finalize/apply 必须使用批量写超时，而不是短控制面超时。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from tools.dm_sync import cloud_client  # noqa: E402
from tools.dm_sync.config import DEFAULT_CLOUD_BATCH_TIMEOUT  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class Recorder(object):
    def __init__(self):
        self.calls = []

    def __call__(self, method, path, body=None, timeout=None):
        self.calls.append((method, path, body, timeout))
        return {"ok": True}


def main():
    print("== CloudClient 批量写超时 ==")
    rec = Recorder()
    c = cloud_client.CloudClient(base_url="http://127.0.0.1:1", token="unit-test-token", timeout=10.0)
    c._request = rec
    c.finalize("dm-1", {"row_count": 3})
    c.apply_batch("dm-1")
    check("finalize 不被 10s 控制面超时截断", rec.calls[0][3] == DEFAULT_CLOUD_BATCH_TIMEOUT and rec.calls[0][3] >= 300.0, rec.calls[0])
    check("apply 不被 10s 控制面超时截断", rec.calls[1][3] == DEFAULT_CLOUD_BATCH_TIMEOUT and rec.calls[1][3] >= 300.0, rec.calls[1])
    check("finalize 路径正确", rec.calls[0][1] == "/api/dm-sync/batches/dm-1/finalize", rec.calls[0])
    check("apply 路径正确", rec.calls[1][1] == "/api/dm-sync/batches/dm-1/apply", rec.calls[1])
    c.apply_batch("dm-2", timeout=7)
    check("显式 timeout 仍被尊重", rec.calls[2][3] == 7, rec.calls[2])
    print("")
    if FAILS:
        print("失败 %d 项" % len(FAILS))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
