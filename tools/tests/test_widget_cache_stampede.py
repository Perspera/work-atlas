# -*- coding: utf-8 -*-
"""Widget cache: same-key requests must share one computation; distinct keys are gated."""
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.domain import widgets  # noqa: E402


def _reset():
    with widgets._CACHE_LOCK:
        widgets._CACHE.clear()
        widgets._INFLIGHT.clear()


def test_same_key_singleflight():
    _reset()
    counter = {"n": 0}
    lock = threading.Lock()
    results = []
    errors = []

    def compute():
        with lock:
            counter["n"] += 1
        time.sleep(0.2)
        return {"value": 42, "items": [1, 2]}

    def worker():
        try:
            results.append(widgets._cache_compute("k-same", compute))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not errors, errors
    assert counter["n"] == 1, counter
    assert len(results) == 6
    assert all(r == {"value": 42, "items": [1, 2]} for r in results)
    assert not widgets._INFLIGHT


def test_failure_cleans_inflight_and_allows_retry():
    _reset()
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            time.sleep(0.05)
            raise RuntimeError("boom")
        return {"ok": True}

    try:
        widgets._cache_compute("k-fail", flaky)
        raise AssertionError("expected RuntimeError")
    except RuntimeError:
        pass
    assert not widgets._INFLIGHT
    assert widgets._cache_compute("k-fail", flaky) == {"ok": True}
    assert widgets._cache_compute("k-fail", flaky) == {"ok": True}
    assert calls["n"] == 2, calls


def test_distinct_keys_limited_concurrency():
    _reset()
    state = {"active": 0, "max": 0}
    lock = threading.Lock()

    def compute_for(i):
        def compute():
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.08)
            with lock:
                state["active"] -= 1
            return {"i": i}
        return compute

    out = {}
    errors = []

    def worker(i):
        try:
            out[i] = widgets._cache_compute("k-gate-%d" % i, compute_for(i))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not errors, errors
    assert len(out) == 5
    assert state["max"] <= 2, state
    assert not widgets._INFLIGHT


def test_cache_key_ignores_global_version():
    """后台落账推进 data_version 时，组件缓存键不应整体变化（否则整屏缓存同时失效）。"""
    common = ("run", "2026-12-30", 7, {"dataset": "x"}, True, False)
    k1 = widgets._cache_key(*common, version=101, context={"period": "day"})
    k2 = widgets._cache_key(*common, version=102, context={"period": "day"})
    assert k1 == k2, (k1, k2)


def test_stale_value_served_while_background_refresh():
    """过期未超上限：先秒回旧值，同时只做一次后台刷新；刷新完成后返回新值。"""
    _reset()
    key = "k-stale"
    with widgets._CACHE_LOCK:
        # 过期但未超过 stale 上限：年龄必须跟随实现里的 TTL，不能写死 60 秒。
        widgets._CACHE[key] = (time.time() - (widgets._CACHE_TTL + 30.0), {"value": "old"})
    calls = []
    done = threading.Event()

    def compute():
        calls.append(1)
        time.sleep(0.15)
        done.set()
        return {"value": "new"}

    assert widgets._cache_compute(key, compute) == {"value": "old"}
    assert widgets._cache_compute(key, compute) == {"value": "old"}
    assert done.wait(2)
    time.sleep(0.05)
    assert widgets._cache_compute(key, compute) == {"value": "new"}
    assert calls == [1], calls
    assert not widgets._INFLIGHT


def test_cache_key_scope_shared_by_scope_not_user():
    """同仓库范围共享缓存键；不同范围、旧调用（无 scope）仍按账号隔离。"""
    base = ("run", "2026-12-30", {"dataset": "trend"}, True, False)
    k1 = widgets._cache_key(base[0], base[1], 1, base[2], base[3], base[4], None, scope="all")
    k2 = widgets._cache_key(base[0], base[1], 2, base[2], base[3], base[4], None, scope="all")
    k3 = widgets._cache_key(base[0], base[1], 1, base[2], base[3], base[4], None,
                            scope="codes:WMWHSE1")
    k4 = widgets._cache_key(base[0], base[1], 2, base[2], base[3], base[4], None,
                            scope="codes:WMWHSE1")
    k5 = widgets._cache_key(base[0], base[1], 1, base[2], base[3], base[4], None)
    k6 = widgets._cache_key(base[0], base[1], 2, base[2], base[3], base[4], None)
    assert k1 == k2, (k1, k2)
    assert k3 == k4, (k3, k4)
    assert k1 != k3, (k1, k3)
    assert k5 != k6, (k5, k6)
    assert k5 != k3, (k5, k3)


def test_run_shares_result_within_scope_and_isolates_other_scope():
    """run() 用 scope 代替 user_id 做缓存隔离：同范围第二个账号不再重算。"""
    _reset()
    orig = widgets._run_uncached
    calls = []

    def fake_run(conn, biz_date, user_id, spec, with_amount=True, archive=False, context=None):
        calls.append(user_id)
        return {"kind": "series", "by": user_id, "values": [1]}

    widgets._run_uncached = fake_run
    try:
        spec = {"dataset": "trend"}
        a = widgets.run(None, "2026-12-30", 1, spec, scope="codes:WMWHSE1")
        b = widgets.run(None, "2026-12-30", 2, spec, scope="codes:WMWHSE1")
        c = widgets.run(None, "2026-12-30", 1, spec, scope="codes:WMWHSE2")
        assert calls == [1, 1], calls
        assert a["by"] == 1 and b["by"] == 1
        assert c["by"] == 1
        assert len(widgets._CACHE) == 2, len(widgets._CACHE)
    finally:
        widgets._run_uncached = orig
        _reset()


def test_background_refresh_yields_to_busy_compute_gate():
    """后台刷新拿不到闸门时立即放弃、保留旧值，不排队阻塞前台；空闲后下一请求可再刷新。"""
    _reset()
    key = "k-bg-yield"
    with widgets._CACHE_LOCK:
        widgets._CACHE[key] = (time.time() - (widgets._CACHE_TTL + 5.0), {"value": "old"})
    calls = []
    assert widgets._COMPUTE_GATE.acquire(False)
    assert widgets._COMPUTE_GATE.acquire(False)
    try:
        def blocked_compute():
            calls.append("x")
            return {"value": "new"}

        assert widgets._cache_compute(key, blocked_compute) == {"value": "old"}
        deadline = time.time() + 2
        while widgets._INFLIGHT and time.time() < deadline:
            time.sleep(0.01)
        assert not widgets._INFLIGHT
        assert calls == [], "后台刷新不应在闸门占满时计算"
    finally:
        widgets._COMPUTE_GATE.release()
        widgets._COMPUTE_GATE.release()

    done = threading.Event()

    def compute():
        calls.append("x")
        done.set()
        return {"value": "new"}

    assert widgets._cache_compute(key, compute) == {"value": "old"}
    assert done.wait(2)
    deadline = time.time() + 2
    while widgets._INFLIGHT and time.time() < deadline:
        time.sleep(0.01)
    assert not widgets._INFLIGHT
    assert widgets._cache_compute(key, compute) == {"value": "new"}
    assert calls == ["x"], calls


if __name__ == "__main__":
    test_same_key_singleflight()
    test_failure_cleans_inflight_and_allows_retry()
    test_distinct_keys_limited_concurrency()
    test_cache_key_ignores_global_version()
    test_stale_value_served_while_background_refresh()
    test_cache_key_scope_shared_by_scope_not_user()
    test_run_shares_result_within_scope_and_isolates_other_scope()
    test_background_refresh_yields_to_busy_compute_gate()
    print("test_widget_cache_stampede: 8 passed")
