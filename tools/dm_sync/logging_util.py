# -*- coding: utf-8 -*-
"""DM 同步机器人的本地日志：只写非敏感摘要，不记录令牌/SQL 全文/行内容。"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import re
from pathlib import Path

from .config import DEFAULT_LOG_FILE


def redact_text(value, secrets=()):
    """把令牌/Bearer/凭据赋值从一段文本中遮蔽；供日志和 CLI 错误输出共用。"""
    message = str(value)
    for secret in secrets or ():
        if secret:
            message = message.replace(str(secret), "[REDACTED]")
    for pattern in RedactingFilter._patterns:
        if pattern.pattern.startswith("(?i)(X-DM"):
            message = pattern.sub(r"\1=[REDACTED]", message)
        elif pattern.pattern.startswith("\\bdck_"):
            message = pattern.sub("[REDACTED]", message)
        elif "Bearer" in pattern.pattern or "bearer" in pattern.pattern:
            message = pattern.sub("Bearer [REDACTED]", message)
        else:
            message = pattern.sub(lambda m: m.group(1) + "=[REDACTED]", message)
    return message


class RedactingFilter(logging.Filter):
    """兜底遮蔽 Bearer 令牌、凭证赋值和 DataDrive Key。"""

    _patterns = (
        re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
        re.compile(r"\bdck_[A-Za-z0-9_-]+"),
        re.compile(r"(?i)(X-DM-Token|X-WMS-Token|token|password|passwd|secret)\s*[:=]\s*\S+"),
    )

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        message = redact_text(message)
        record.msg = message
        record.args = ()
        return True


def _logger(name="dm_sync"):
    return logging.getLogger(name)


def _ensure_parent(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)


def _file_logger(name="dm_sync", log_file=None, level=logging.INFO):
    """配置文件日志；同一路径重复调用不重复加 handler。"""
    log = _logger(name)
    log.setLevel(level)
    path = Path(log_file or DEFAULT_LOG_FILE)
    _ensure_parent(path)
    resolved = str(path.resolve())
    for handler in log.handlers:
        if isinstance(handler, logging.FileHandler) and getattr(handler, "baseFilename", None) == resolved:
            return log
    handler = logging.FileHandler(resolved, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter())
    log.addHandler(handler)
    return log


def setup_logging(log_file=None, verbose=False, name="dm_sync"):
    """同时支持控制台（stderr）和文件；可被 CLI 调用。"""
    level = logging.DEBUG if verbose else logging.INFO
    log = _file_logger(name, log_file, level)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in log.handlers):
        console = logging.StreamHandler()
        console.setLevel(level)
        console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        console.addFilter(RedactingFilter())
        log.addHandler(console)
    log.setLevel(level)
    return log


def get_logger(name="dm_sync"):
    return _logger(name)


def log_event(log, level, event, **fields):
    """结构化单行日志：event=... key=value（值里剔除换行）。"""
    parts = ["event=" + str(event)]
    for key in sorted(fields):
        value = fields[key]
        if value is None:
            continue
        text = str(value).replace("\r", " ").replace("\n", " ").strip()
        if len(text) > 500:
            text = text[:500] + "…"
        if any(ch.isspace() for ch in text) or "=" in text:
            text = repr(text)
        parts.append("%s=%s" % (key, text))
    log.log(level, " ".join(parts))


def log_file_tail(log_file=None, lines=200):
    path = Path(log_file or DEFAULT_LOG_FILE)
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    lines = max(1, min(int(lines), 2000))
    return content[-lines:]
