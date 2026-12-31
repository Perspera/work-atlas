# -*- coding: utf-8 -*-
"""SSE Hub 多 scope 合并投递回归（2026-12-30）。

覆盖：
- 同一广播窗口内不同 scope 的事件全部投递；
- 同一 scope 在一个窗口内只保留最新一条；
- 不同 scope 数量超过上限时本轮降级为 global 哨兵，不静默丢事件；
- 单个慢连接队列满时不影响其它连接，并用 global 哨兵兜底。
"""
import os
import queue
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.runtime import Hub  # noqa: E402


def drain(q):
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            return items


def window_hub():
    """新建一个处于广播窗口内的 Hub：不等待真实 180 秒，也不随机错峰。"""
    hub = Hub()
    hub.MIN_INTERVAL = 3600.0
    hub.SPREAD = 0.0
    # 首次广播通常立即发送（_last_sent 初始为 0）；这里让本次广播进入合并窗口。
    hub._last_sent = time.time()
    return hub


def flush_window(hub):
    timer = hub._timer
    hub._flush()
    if timer is not None:
        timer.cancel()


def main():
    passed = failed = 0

    def check(name, cond, detail=None):
        nonlocal passed, failed
        if cond:
            passed += 1
            print("OK   " + name)
        else:
            failed += 1
            print("FAIL " + name + " :: " + repr(detail))

    # 1. 同一窗口 W1、W2、global：三条全部投递，顺序与广播一致。
    hub = window_hub()
    q = hub.register()
    hub.broadcast(10, "warehouse:WMWHSE1")
    hub.broadcast(11, "warehouse:WMWHSE2")
    hub.broadcast(12, "global")
    check("窗口内不同 scope 均保留在待发送队列",
          list(hub._pending) == ["warehouse:WMWHSE1", "warehouse:WMWHSE2", "global"],
          hub._pending)
    flush_window(hub)
    items = drain(q)
    check("同一窗口 scope 全量投递",
          items == [
              {"version": 10, "scope": "warehouse:WMWHSE1"},
              {"version": 11, "scope": "warehouse:WMWHSE2"},
              {"version": 12, "scope": "global"},
          ], items)
    check("发送后队列清空", hub._pending == {}, hub._pending)
    hub.unregister(q)

    # 2. 同一 scope 多次广播：只留最新一条；顺序按最近一次广播排列。
    hub = window_hub()
    q = hub.register()
    hub.broadcast(20, "warehouse:WMWHSE1")
    hub.broadcast(21, "warehouse:WMWHSE2")
    hub.broadcast(22, "warehouse:WMWHSE1")
    check("同 scope 仅保留最新值", hub._pending.get("warehouse:WMWHSE1") == {
        "version": 22, "scope": "warehouse:WMWHSE1"}, hub._pending)
    flush_window(hub)
    items = drain(q)
    check("同 scope 合并后其它 scope 不丢，最新事件在后",
          items == [
              {"version": 21, "scope": "warehouse:WMWHSE2"},
              {"version": 22, "scope": "warehouse:WMWHSE1"},
          ], items)
    hub.unregister(q)

    # 3. scope 数超过上限：本轮降级为 global；后续事件只刷新哨兵版本。
    hub = window_hub()
    hub.MAX_PENDING_SCOPES = 2
    q = hub.register()
    hub.broadcast(30, "warehouse:WMWHSE1")
    hub.broadcast(31, "warehouse:WMWHSE2")
    hub.broadcast(32, "warehouse:WMWHSE3")
    check("超过 scope 上限降级为 global 哨兵",
          hub._overflowed and hub._pending == {"global": {"version": 32, "scope": "global"}},
          (hub._overflowed, hub._pending))
    hub.broadcast(33, "warehouse:WMWHSE4")
    check("降级后待发送队列仍有界，哨兵更新到最新版本",
          hub._pending == {"global": {"version": 33, "scope": "global"}},
          hub._pending)
    flush_window(hub)
    items = drain(q)
    check("降级窗口只投递一条 global，不投递被合并掉的明细",
          items == [{"version": 33, "scope": "global"}], items)
    check("发送后降级标记复位", hub._overflowed is False, hub._overflowed)
    hub.unregister(q)

    # 4. 单连接队列已满：不阻塞、不影响其它连接，慢连接收到 global 兜底。
    hub = window_hub()
    fast = hub.register()
    slow = queue.Queue(maxsize=1)
    slow.put({"version": 1, "scope": "warehouse:OLD"})
    hub._clients.append(slow)
    hub.broadcast(40, "warehouse:WMWHSE1")
    hub.broadcast(41, "warehouse:WMWHSE2")
    started = time.time()
    flush_window(hub)
    elapsed = time.time() - started
    check("广播不为满队列的慢连接等待", elapsed < 0.5, elapsed)
    fast_items = drain(fast)
    check("其它连接仍收到全部 scope 事件",
          fast_items == [
              {"version": 40, "scope": "warehouse:WMWHSE1"},
              {"version": 41, "scope": "warehouse:WMWHSE2"},
          ], fast_items)
    slow_items = drain(slow)
    check("慢连接旧积压被替换为最新 global 哨兵",
          slow_items == [{"version": 41, "scope": "global"}], slow_items)
    hub.unregister(fast)

    print("PASSED=%d FAILED=%d" % (passed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
