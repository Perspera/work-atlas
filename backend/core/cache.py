# -*- coding: utf-8 -*-
"""进程内 TTL 缓存（带同键单飞）。

为什么需要它：人工作业量一页会并发打十几个组件请求，每个组件都要算一次
`labor_stats`（单次 ~700ms）。有了同键单飞，只有第一个请求真正计算，其余请求
等它算完后直接复用，避免「页面越复杂、重复计算越多」。

口径：本服务是单进程 `ThreadingHTTPServer`，进程内缓存足够；多进程部署时只是
退化成各进程各算一次，不会算错。缓存键必须带 `db.get_version(conn)`，数据一变
（`db.bump_version`）键就变了，不需要手动失效。
"""
import copy
import threading
import time

_MISSING = object()


class TtlCache:
    """固定容量的 TTL 缓存，同一个键同时只允许一个线程计算。"""

    def __init__(self, ttl=30.0, maxsize=512, wait_timeout=30.0):
        self.ttl = float(ttl)
        self.maxsize = int(maxsize)
        self.wait_timeout = float(wait_timeout)
        self._lock = threading.Lock()
        self._data = {}      # key -> (expire_at, value)
        self._inflight = {}  # key -> threading.Event

    # ---------------------------------------------------------------- 基础读写
    def get(self, key, default=None):
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return default
            expire_at, value = hit
            if expire_at < time.time():
                self._data.pop(key, None)
                return default
            return value

    def put(self, key, value):
        with self._lock:
            self._trim_locked()
            self._data[key] = (time.time() + self.ttl, value)

    def clear(self):
        with self._lock:
            self._data.clear()

    def _trim_locked(self):
        """超出容量时按写入顺序淘汰最早的条目。"""
        while len(self._data) >= self.maxsize:
            oldest = next(iter(self._data), None)
            if oldest is None:
                break
            self._data.pop(oldest, None)

    # ---------------------------------------------------------------- 单飞取数
    def get_or_compute(self, key, compute, copy_value=False):
        """命中直接返回；未命中时同键只让一个线程执行 compute。

        compute 抛异常时不会写入缓存，等待线程会自己算（宁可重复也不返回坏值）。
        """
        hit = self._lookup(key)
        if hit is not _MISSING:
            return copy.deepcopy(hit) if copy_value else hit

        with self._lock:
            hit = self._lookup_locked(key)
            if hit is not _MISSING:
                return copy.deepcopy(hit) if copy_value else hit
            event = self._inflight.get(key)
            owner = event is None
            if owner:
                event = threading.Event()
                self._inflight[key] = event

        if not owner:
            event.wait(self.wait_timeout)
            hit = self._lookup(key)
            if hit is not _MISSING:
                return copy.deepcopy(hit) if copy_value else hit
            return compute()

        try:
            value = compute()
            self.put(key, value)
            return copy.deepcopy(value) if copy_value else value
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            event.set()

    def _lookup(self, key):
        return self.get(key, _MISSING)

    def _lookup_locked(self, key):
        hit = self._data.get(key)
        if hit is None:
            return _MISSING
        expire_at, value = hit
        if expire_at < time.time():
            self._data.pop(key, None)
            return _MISSING
        return value
