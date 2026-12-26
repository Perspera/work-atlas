# -*- coding: utf-8 -*-
"""DM 采集机器人的短暂重试、熔断与只读错误分级。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


class FatalRemoteError(Exception):
    """DM/DataDrive 返回的不可重试错误（只读 SQL、参数、权限或结果结构错误）。"""


class TransientRemoteError(Exception):
    """网络超时、5xx、429 等可重试错误。"""


_RATE_TOKENS = (
    "too many requests", "rate limit", "temporarily unavailable", "server busy",
    "系统繁忙", "请求过于频繁", "http 429", "http 502", "http 503", "http 504",
    "connection reset", "timed out", "timeout", "bad gateway", "service unavailable",
)
_FATAL_TOKENS = (
    "not implemented", "client_http_not_implemented", "invalid token", "unauthorized",
    "forbidden", "access denied", "permission denied", "syntax error", "syntaxerro",
    "无效的表或视图", "无效的列", "表或视图不存在", "列不存在", "不支持的语法",
    "sql 错误", "sql错误", "无效的 sql", "invalid sql", "no such tool", "unknown tool",
    "method not found", "invalid params", "参数错误", "only read", "readonly", "read-only",
)


def classify_remote_error(message):
    """把错误文本粗分类；无法确认的保持 FatalRemoteError（不盲目重试写/语法错）。"""
    text = str(message or "").lower()
    for token in _FATAL_TOKENS:
        if token.lower() in text:
            return FatalRemoteError
    for token in _RATE_TOKENS:
        if token in text:
            return TransientRemoteError
    if any(code in text for code in (" 500 ", " 429 ", " 502 ", " 503 ", " 504 ", "500 internal", "service temporarily")):
        return TransientRemoteError
    return FatalRemoteError


def transient_from_exception(exc):
    if isinstance(exc, (TransientRemoteError, FatalRemoteError)):
        return isinstance(exc, TransientRemoteError)
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    text = str(exc).lower()
    for token in _RATE_TOKENS:
        if token in text:
            return True
    if any(code in text for code in (" 500 ", " 429 ", " 502 ", " 503 ", " 504 ", "http 500", "http 429", "http 502", "http 503", "http 504")):
        return True
    return False


@dataclass
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 8.0
    sleep_fn: object = None
    clock: object = field(default_factory=lambda: time.monotonic)

    def sleep(self, seconds):
        if self.sleep_fn is not None:
            self.sleep_fn(seconds)
        elif seconds > 0:
            time.sleep(seconds)

    def delay_for(self, attempt):
        return min(self.max_delay, self.base_delay * (2 ** max(0, attempt - 1)))


@dataclass
class CircuitBreaker:
    threshold: int = 3
    cooldown_seconds: float = 60.0
    clock: object = time.monotonic
    consecutive_failures: int = 0
    opened_at: float = None
    lock: object = field(default_factory=threading.RLock, repr=False, compare=False)

    def allow(self):
        with self.lock:
            if self.opened_at is None:
                return True
            if self.clock() - self.opened_at >= self.cooldown_seconds:
                # 冷却结束后放行一次探测；若再失败会立刻重新打开。
                self.opened_at = None
                self.consecutive_failures = self.threshold
                return True
            return False

    def record_success(self):
        with self.lock:
            self.consecutive_failures = 0
            self.opened_at = None

    def record_failure(self):
        with self.lock:
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.threshold:
                self.opened_at = self.clock()
            return self.opened_at is not None

    def is_open(self):
        with self.lock:
            return self.opened_at is not None and (self.clock() - self.opened_at < self.cooldown_seconds)

    def state(self):
        with self.lock:
            return {
                "consecutive_failures": self.consecutive_failures,
                "open": self.opened_at is not None
                and (self.clock() - self.opened_at < self.cooldown_seconds),
                "opened_at": self.opened_at,
            }


def call_with_retry(fn, policy=None, breaker=None, should_retry=None):
    """调用 fn；仅对可重试错误做有上限重试，并驱动熔断计数。"""
    policy = policy or RetryPolicy()
    should_retry = should_retry or transient_from_exception
    last_exc = None
    for attempt in range(1, policy.attempts + 1):
        if breaker is not None and not breaker.allow():
            raise TransientRemoteError("熔断已打开，暂停调用 DataDrive")
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - 由 should_retry 决定是否重试
            last_exc = exc
            retryable = bool(should_retry(exc))
            if breaker is not None:
                if retryable:
                    breaker.record_failure()
                else:
                    # 语法错误/鉴权失败不代表通道坏掉，不增加网络熔断计数。
                    pass
            if not retryable or attempt >= policy.attempts:
                if isinstance(exc, FatalRemoteError) or not retryable:
                    raise
                raise TransientRemoteError("%s（已重试 %d 次）" % (exc, attempt)) from exc
            policy.sleep(policy.delay_for(attempt))
            continue
        if breaker is not None:
            breaker.record_success()
        return result
    raise TransientRemoteError(str(last_exc) if last_exc else "调用失败")
