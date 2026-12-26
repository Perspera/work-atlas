# -*- coding: utf-8 -*-
"""DM 批次日窗口的固定时区工具。

批次 window_start/window_end 是调度器在配置时区下的本地墙钟时间。不同时区或
夏令时切换后，墙钟字符串不能直接比较早晚；落账闸门统一换算成 UTC 绝对时刻。
"""
from __future__ import annotations

import datetime as _dt
import json
import re

from backend.core import db

DEFAULT_DM_SCHEDULE_UTC_OFFSET = "+08:00"
SCHEDULER_CONFIG_META_KEY = "dm_sync_scheduler_config_v1"
OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")
WINDOW_FORMAT = "%Y-%m-%d %H:%M:%S"


def normalize_utc_offset(value):
    """校验并规范化 ±HH:MM；非法值抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError("schedule_utc_offset 必须是 ±HH:MM 字符串")
    match = OFFSET_RE.match(value)
    if not match:
        raise ValueError("schedule_utc_offset 必须形如 +08:00")
    sign, hours_text, minutes_text = match.groups()
    hours, minutes = int(hours_text), int(minutes_text)
    total_minutes = (1 if sign == "+" else -1) * (hours * 60 + minutes)
    if minutes > 59 or total_minutes < -12 * 60 or total_minutes > 14 * 60:
        raise ValueError("schedule_utc_offset 超出 UTC-12:00 至 UTC+14:00 范围")
    if hours == 0 and minutes == 0:
        return "+00:00"
    return "%s%02d:%02d" % (sign, hours, minutes)


def timezone_from_offset(offset):
    normalized = normalize_utc_offset(offset)
    sign = 1 if normalized[0] == "+" else -1
    hours, minutes = int(normalized[1:3]), int(normalized[4:6])
    return _dt.timezone(sign * _dt.timedelta(hours=hours, minutes=minutes))


def window_to_utc(window, offset):
    """把批次墙钟窗口边界换算为 UTC aware datetime。"""
    local = _dt.datetime.strptime(str(window or ""), WINDOW_FORMAT)
    return local.replace(tzinfo=timezone_from_offset(offset)).astimezone(_dt.timezone.utc)


def format_utc(moment):
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def effective_schedule_offset(conn):
    """云端当前生效的调度时区；未配置/损坏时回退北京时间。"""
    raw = db.get_meta(conn, SCHEDULER_CONFIG_META_KEY)
    if raw:
        try:
            doc = json.loads(raw)
            offset = (doc.get("config") or {}).get("schedule_utc_offset")
            return normalize_utc_offset(offset)
        except (TypeError, ValueError, AttributeError):
            pass
    return DEFAULT_DM_SCHEDULE_UTC_OFFSET
