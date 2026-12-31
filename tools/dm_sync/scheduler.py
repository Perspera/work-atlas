# -*- coding: utf-8 -*-
"""DM 同步定时执行器（Windows 计划任务每个触发点调用一次）。

用法（在仓库根目录）：
    python -m tools.dm_sync.scheduler check
    python -m tools.dm_sync.scheduler run

调度参数全部在 ``tools/dm_sync/scheduler.json``：
- ``active_start`` / ``active_end``：每天允许启动同步的时间段（本机时间，起止分钟均含，支持跨夜）。
- ``rolling_days``：每个查询各自回溯的天数（按 (当前时间 - N 天, 当前时间] 取数并增量落账）。
- ``enabled``：总开关；``warehouse`` / ``workers`` / ``cloud_base_url``：仓库、并发与云端地址。

计划任务每 5 分钟触发一次；非运行时间段、已禁用或已有实例在运行时直接退出（退出码 0），
不在本模块内做网络重试之外的等待，也不并行启动第二个同步实例。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "tools.dm_sync"

from . import config, datadrive_profiles as dd, registry, runner, watermark  # noqa: E402
from . import node_identity  # noqa: E402
from .cloud_client import CloudClient  # noqa: E402
from .logging_util import get_logger, log_event, redact_text, setup_logging  # noqa: E402

DEFAULT_CONFIG_FILE = config.DM_SYNC_DIR / "scheduler.json"
DEFAULT_LOG_FILE = config.DM_SYNC_DIR / "logs" / "scheduler.log"
DEFAULT_LOCK_FILE = config.DM_SYNC_DIR / "logs" / "scheduler.lock"
DEFAULT_STATE_FILE = config.DM_SYNC_DIR / "logs" / "scheduler_last.json"
DEFAULT_NODE_FILE = node_identity.DEFAULT_NODE_FILE
LEASE_HEARTBEAT_SECONDS = 60.0

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_OFFSET_RE = re.compile(r"^([+-])([01]\d|2[0-3]):([0-5]\d)$")
_BUSINESS_KEYS = {
    "version", "enabled", "warehouse", "active_start", "active_end",
    "rolling_days", "workers", "schedule_utc_offset",
}
# 可选字段：缺省时完全不进入规范化结果，保证现有云端 scheduler-runtime 配置零变化。
_OPTIONAL_KEYS = {"watermark"}
_ALLOWED_KEYS = _BUSINESS_KEYS | _OPTIONAL_KEYS | {"cloud_base_url"}
_CLOUD_BOOTSTRAP_KEYS = {"config_source", "cloud_base_url", "timeout", "watermark"}
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


class SchedulerError(Exception):
    """调度配置或执行前校验错误。"""


class RemoteConfigError(SchedulerError):
    """无法取得云端 DM 调度配置（网络、鉴权或服务端错误）。"""


class RemoteConfigInvalid(SchedulerError):
    """云端返回的 DM 调度配置不符合本地校验规则。"""


def _time_text(value):
    return value.strftime(_TIME_FORMAT)


def normalize_now(now=None):
    """把 None / datetime / 时间字符串统一成带时区的秒级 datetime。

    无时区的输入按本机时区解释（与旧 CLI 使用本机时间的行为一致）；取数窗口仍按
    本机时间拼接，只有“运行时间段”的判定使用 ``schedule_utc_offset``。
    """
    if now is None:
        return dt.datetime.now().astimezone().replace(microsecond=0)
    if isinstance(now, dt.datetime):
        if now.tzinfo is None:
            return now.astimezone().replace(microsecond=0)
        return now.replace(microsecond=0)
    if isinstance(now, str):
        try:
            return dt.datetime.strptime(now, _TIME_FORMAT).astimezone()
        except ValueError:
            raise SchedulerError("now 必须是 YYYY-MM-DD HH:MM:SS 格式：%r" % (now,)) from None
    raise SchedulerError("now 必须是 datetime、时间字符串或 None")


def _minutes(text, field):
    if not isinstance(text, str):
        raise SchedulerError("%s 必须是 HH:MM 字符串" % field)
    match = _TIME_RE.match(text)
    if not match:
        raise SchedulerError("%s 必须是 HH:MM（00:00–23:59）：%r" % (field, text))
    return int(match.group(1)) * 60 + int(match.group(2))


def _offset_timezone(text):
    if not isinstance(text, str):
        raise SchedulerError("schedule_utc_offset 必须是如 +09:00 的字符串")
    match = _OFFSET_RE.match(text)
    if not match:
        raise SchedulerError("schedule_utc_offset 必须是 ±HH:MM（如 +09:00）：%r" % (text,))
    sign = 1 if match.group(1) == "+" else -1
    minutes = int(match.group(2)) * 60 + int(match.group(3))
    return dt.timezone(dt.timedelta(minutes=sign * minutes))


def in_active_window(now, active_start, active_end):
    """判断 now（datetime）是否在运行时间段内；起止分钟均包含，支持跨夜。"""
    start = _minutes(active_start, "active_start")
    end = _minutes(active_end, "active_end")
    current = now.hour * 60 + now.minute
    if start < end:
        return start <= current <= end
    if start > end:
        return current >= start or current <= end
    raise SchedulerError("active_start 与 active_end 不能相同（全天请配 00:00–23:59）")


def load_query_limits():
    limits = {}
    for item in registry.discover_queries():
        manifest = item["manifest"]
        limits[manifest["code"]] = manifest["max_window_days"]
    return limits


def _clean_watermark(raw, query_limits=None):
    """校验可选的 watermark 配置块（供业务配置与本地云端启动配置共用）。"""
    known = set(query_limits) if query_limits else None
    try:
        return watermark.clean_config(raw, known_queries=known)
    except watermark.WatermarkConfigError as exc:
        raise SchedulerError(str(exc)) from None


def plan_due_tasks(cfg, schedule_now, work_budget_seconds=240):
    """v2 纯函数：算出当前这个 5 分钟 tick 到期的任务与相位释放秒数（不取数、不执行）。

    - 每仓按自己的 active_start/active_end 判定；
    - tick_index = (now_min - active_start_min) // 5（从当天仓时段开头起算，错过 tick 不补）；
    - ship: tick_index % (ship.interval_min/5) == 0；
    - receipt: tick_index % (receipt.interval_min/5) == receipt.offset_ticks；
    - 三个状态快照数据集（未收结余/箱状态/已装箱未发运）跟随 receipt 到点，同仓内按
      “发运→入库→快照”执行；整仓最新快照，窗口天数取各 manifest 默认 14 天；
    - 相位只在 work_budget 内错峰：release_after_seconds = phase * (work_budget // phase_count)；
    - 返回按 (release_after_seconds, 是否发运, 仓编码) 排序（稳定排序保持同仓内的任务顺序）。
    """
    if not cfg.get("enabled"):
        return []
    now_min = schedule_now.hour * 60 + schedule_now.minute
    phase_count = int(cfg.get("phase_count") or 0)
    if phase_count < 1:
        raise SchedulerError("phase_count 必须 ≥ 1")
    step = max(1, int(work_budget_seconds) // phase_count)
    tasks = []
    for item in cfg.get("warehouses") or []:
        if not item.get("enabled"):
            continue
        code = item["code"]
        start = _minutes(item["active_start"], code + ".active_start")
        end = _minutes(item["active_end"], code + ".active_end")
        if start < end:
            inside = start <= now_min <= end
        else:
            inside = now_min >= start or now_min <= end
        if not inside:
            continue
        tick = (now_min - start) // 5 if now_min >= start else (now_min + 1440 - start) // 5
        release = int(item["phase"]) * step
        ship = item["ship"]
        ship_every = int(ship["interval_min"]) // 5
        if ship_every > 0 and tick % ship_every == 0:
            tasks.append({
                "warehouse_code": code, "query_code": "ship_tracking", "kind": "ship",
                "phase": int(item["phase"]), "release_after_seconds": release,
                "interval_min": int(ship["interval_min"]), "window_days": int(ship["window_days"]),
                "tick_index": tick,
            })
        receipt = item["receipt"]
        every = int(receipt["interval_min"]) // 5
        if every > 0 and tick % every == int(receipt["offset_ticks"]):
            tasks.append({
                "warehouse_code": code, "query_code": "receipt_putaway", "kind": "receipt",
                "phase": int(item["phase"]), "release_after_seconds": release,
                "interval_min": int(receipt["interval_min"]), "window_days": int(receipt["window_days"]),
                "tick_index": tick,
            })
            for snapshot_code, snapshot_days in (SNAPSHOT_TASKS if SNAPSHOT_PLAN_ENABLED else ()):
                tasks.append({
                    "warehouse_code": code, "query_code": snapshot_code, "kind": "snapshot",
                    "phase": int(item["phase"]), "release_after_seconds": release,
                    "interval_min": int(receipt["interval_min"]),
                    "window_days": snapshot_days, "tick_index": tick,
                })
    tasks.sort(key=lambda t: (t["release_after_seconds"], t["kind"] != "ship", t["warehouse_code"]))
    return tasks


def _clean_business_values(raw, query_limits=None, warehouses=None):
    if not isinstance(raw, dict):
        raise SchedulerError("调度配置必须是 JSON 对象")
    if raw["version"] != 1 or isinstance(raw["version"], bool):
        raise SchedulerError("version 必须为 1")
    if not isinstance(raw["enabled"], bool):
        raise SchedulerError("enabled 必须是 true / false")
    if not isinstance(raw["warehouse"], str) or not raw["warehouse"].strip():
        raise SchedulerError("warehouse 必须是非空字符串")
    warehouse_code = raw["warehouse"].strip()
    if warehouses is None:
        warehouses = {w["code"]: w for w in registry.load_warehouses()}
    if warehouse_code not in warehouses:
        raise SchedulerError("未知仓库 code：%s" % warehouse_code)
    if query_limits is None:
        query_limits = load_query_limits()
    if _minutes(raw["active_start"], "active_start") == _minutes(raw["active_end"], "active_end"):
        raise SchedulerError("active_start 与 active_end 不能相同（全天请配 00:00–23:59）")
    _offset_timezone(raw["schedule_utc_offset"])

    rolling_days = raw["rolling_days"]
    if not isinstance(rolling_days, dict) or not rolling_days:
        raise SchedulerError("rolling_days 必须是非空对象，如 {\"ship_tracking\": 3}")
    clean_days = {}
    for code, days in rolling_days.items():
        if code not in query_limits:
            raise SchedulerError("rolling_days 含未知查询 code：%s" % code)
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            raise SchedulerError("rolling_days[%s] 必须是正整数" % code)
        if days > query_limits[code]:
            raise SchedulerError(
                "rolling_days[%s]=%d 超过 manifest.max_window_days=%d"
                % (code, days, query_limits[code])
            )
        clean_days[code] = days

    workers = raw["workers"]
    if not isinstance(workers, int) or isinstance(workers, bool) or not (1 <= workers <= config.MAX_WORKERS):
        raise SchedulerError("workers 必须是 1-%d 的整数" % config.MAX_WORKERS)
    clean = {
        "version": 1,
        "enabled": bool(raw["enabled"]),
        "warehouse": warehouse_code,
        "active_start": raw["active_start"],
        "active_end": raw["active_end"],
        "rolling_days": clean_days,
        "workers": workers,
        "schedule_utc_offset": raw["schedule_utc_offset"],
    }
    if "watermark" in raw:
        clean["watermark"] = _clean_watermark(raw["watermark"], query_limits)
    return clean


def _validate_base_url(value, field="cloud_base_url"):
    if not isinstance(value, str) or not re.match(r"^https?://[^\s/]+", value):
        raise SchedulerError("%s 必须是 http(s):// 开头的地址" % field)
    return value.rstrip("/")


def validate_business_config(raw, query_limits=None, warehouses=None):
    """校验线上/执行共用的业务字段（不含 cloud_base_url）；不联网。"""
    if not isinstance(raw, dict):
        raise SchedulerError("调度配置必须是 JSON 对象")
    if raw.get("version") == 2 and not isinstance(raw.get("version"), bool):
        return _clean_v2(raw, query_limits=query_limits, warehouses=warehouses)
    unknown = sorted(set(raw) - (_BUSINESS_KEYS | _OPTIONAL_KEYS))
    if unknown:
        raise SchedulerError("调度配置含未知字段：%s" % ", ".join(unknown))
    missing = sorted(_BUSINESS_KEYS - set(raw))
    if missing:
        raise SchedulerError("调度配置缺少字段：%s" % ", ".join(missing))
    return _clean_business_values(raw, query_limits=query_limits, warehouses=warehouses)


_V2_KEYS = {"version", "enabled", "schedule_utc_offset", "workers", "phase_count", "warehouses", "watermark"}
_V2_REQUIRED_KEYS = _V2_KEYS - _OPTIONAL_KEYS
_V2_WH_KEYS = {"code", "enabled", "phase", "active_start", "active_end", "ship", "receipt"}
_V2_SHIP_KEYS = {"interval_min", "window_days"}
_V2_RECEIPT_KEYS = {"interval_min", "offset_ticks", "window_days"}
# 状态快照跟随每仓 receipt 到点（v2 计划）；窗口天数与各自 manifest 的 window_days 一致。
SNAPSHOT_TASKS = (
    ("unreceived_balance", 14),
    ("box_status", 14),
    ("box_unshipped", 14),
)
# 安全闸：云端落账/页面支持 snapshot_only 发布前保持 False，避免本机计划任务先派发新查询打旧后端；
# 发布后端后翻为 True（本地任务每次新进程加载工作树代码即生效）。
SNAPSHOT_PLAN_ENABLED = True


def _require_int(value, field, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchedulerError("%s 必须是整数" % field)
    if low is not None and value < low:
        raise SchedulerError("%s 不能小于 %d" % (field, low))
    if high is not None and value > high:
        raise SchedulerError("%s 不能大于 %d" % (field, high))
    return value


def _clean_v2(raw, query_limits=None, warehouses=None):
    """多仓配置 schema v2（施工版 §4.1/§4.3）：每个仓一条自限配置；只校验不执行。"""
    unknown = sorted(set(raw) - _V2_KEYS)
    if unknown:
        raise SchedulerError("调度配置含未知字段：%s" % ", ".join(unknown))
    missing = sorted(_V2_REQUIRED_KEYS - set(raw))
    if missing:
        raise SchedulerError("调度配置缺少字段：%s" % ", ".join(missing))
    if not isinstance(raw["enabled"], bool):
        raise SchedulerError("enabled 必须是 true / false")
    _offset_timezone(raw["schedule_utc_offset"])
    workers = _require_int(raw["workers"], "workers", 1, config.MAX_WORKERS)
    phase_count = _require_int(raw["phase_count"], "phase_count", 1, 16)
    if query_limits is None:
        query_limits = load_query_limits()
    if warehouses is None:
        warehouses = {w["code"]: w for w in registry.load_warehouses()}
    items = raw["warehouses"]
    if not isinstance(items, list) or not items:
        raise SchedulerError("warehouses 必须是非空数组")
    seen = set()
    clean_items = []
    for index, item in enumerate(items):
        label = "warehouses[%d]" % index
        if not isinstance(item, dict):
            raise SchedulerError("%s 必须是对象" % label)
        bad = sorted(set(item) - _V2_WH_KEYS)
        if bad:
            raise SchedulerError("%s 含未知字段：%s" % (label, ", ".join(bad)))
        lack = sorted(_V2_WH_KEYS - set(item))
        if lack:
            raise SchedulerError("%s 缺少字段：%s" % (label, ", ".join(lack)))
        code = item["code"]
        if not isinstance(code, str) or not code.strip():
            raise SchedulerError("%s.code 必须是非空字符串" % label)
        code = code.strip()
        if code in seen:
            raise SchedulerError("warehouses 含重复仓库：%s" % code)
        seen.add(code)
        target = warehouses.get(code)
        if target is None:
            raise SchedulerError("未知仓库 code：%s" % code)
        if not target.get("enabled"):
            raise SchedulerError("仓库 %s 已停用，不能出现在调度配置中" % code)
        if not isinstance(item["enabled"], bool):
            raise SchedulerError("%s.enabled 必须是 true / false" % code)
        phase = _require_int(item["phase"], code + ".phase", 0, phase_count - 1)
        if _minutes(item["active_start"], code + ".active_start") == _minutes(
            item["active_end"], code + ".active_end"
        ):
            raise SchedulerError("%s.active_start 与 active_end 不能相同" % code)
        ship = item["ship"]
        if not isinstance(ship, dict) or set(ship) != _V2_SHIP_KEYS:
            raise SchedulerError("%s.ship 必须且只能包含 interval_min、window_days" % code)
        ship_interval = _require_int(ship["interval_min"], code + ".ship.interval_min", 5, 240)
        if ship_interval % 5:
            raise SchedulerError("%s.ship.interval_min 必须是 5 的倍数" % code)
        ship_window = _require_int(ship["window_days"], code + ".ship.window_days", 1, query_limits["ship_tracking"])
        receipt = item["receipt"]
        if not isinstance(receipt, dict) or set(receipt) != _V2_RECEIPT_KEYS:
            raise SchedulerError("%s.receipt 必须且只能包含 interval_min、offset_ticks、window_days" % code)
        receipt_interval = _require_int(receipt["interval_min"], code + ".receipt.interval_min", 5, 240)
        if receipt_interval % 5:
            raise SchedulerError("%s.receipt.interval_min 必须是 5 的倍数" % code)
        offset_ticks = _require_int(
            receipt["offset_ticks"], code + ".receipt.offset_ticks", 0, receipt_interval // 5 - 1
        )
        receipt_window = _require_int(receipt["window_days"], code + ".receipt.window_days", 1, query_limits["receipt_putaway"])
        clean_items.append({
            "code": code,
            "enabled": bool(item["enabled"]),
            "phase": phase,
            "active_start": item["active_start"],
            "active_end": item["active_end"],
            "ship": {"interval_min": ship_interval, "window_days": ship_window},
            "receipt": {
                "interval_min": receipt_interval,
                "offset_ticks": offset_ticks,
                "window_days": receipt_window,
            },
        })
    clean = {
        "version": 2,
        "enabled": bool(raw["enabled"]),
        "schedule_utc_offset": raw["schedule_utc_offset"],
        "workers": workers,
        "phase_count": phase_count,
        "warehouses": clean_items,
    }
    if "watermark" in raw:
        clean["watermark"] = _clean_watermark(raw["watermark"], query_limits)
    return clean


def validate_config(raw, query_limits=None, warehouses=None):
    """校验本地文件模式配置（业务字段 + cloud_base_url）；不联网。"""
    if not isinstance(raw, dict):
        raise SchedulerError("调度配置必须是 JSON 对象")
    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        raise SchedulerError("调度配置含未知字段：%s" % ", ".join(unknown))
    missing = sorted((_BUSINESS_KEYS | {"cloud_base_url"}) - set(raw))
    if missing:
        raise SchedulerError("调度配置缺少字段：%s" % ", ".join(missing))
    base_url = _validate_base_url(raw["cloud_base_url"])
    cfg = _clean_business_values(raw, query_limits=query_limits, warehouses=warehouses)
    cfg["cloud_base_url"] = base_url
    return cfg


def _read_config_json(path=None):
    config_path = Path(path or DEFAULT_CONFIG_FILE)
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SchedulerError("找不到调度配置：%s" % config_path) from None
    except json.JSONDecodeError as exc:
        raise SchedulerError("调度配置不是合法 JSON（%s）：%s" % (config_path, exc)) from None
    except OSError as exc:
        raise SchedulerError("读取调度配置失败（%s）：%s" % (config_path, exc)) from None


def load_scheduler_config(path=None):
    """读取并校验本地文件模式的完整调度配置（含 cloud_base_url）。"""
    raw = _read_config_json(path)
    cfg = validate_config(raw)
    return cfg


def validate_cloud_bootstrap(raw):
    """校验云端模式的启动配置（只含连接信息，不保存令牌与业务参数）。"""
    if not isinstance(raw, dict):
        raise SchedulerError("云端启动配置必须是 JSON 对象")
    unknown = sorted(set(raw) - _CLOUD_BOOTSTRAP_KEYS)
    if unknown:
        raise SchedulerError("云端启动配置含未知字段：%s" % ", ".join(unknown))
    missing = sorted({"config_source", "cloud_base_url"} - set(raw))
    if missing:
        raise SchedulerError("云端启动配置缺少字段：%s" % ", ".join(missing))
    if raw.get("config_source") != "cloud":
        raise SchedulerError("config_source 仅支持 cloud")
    timeout = raw.get("timeout", 10.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (0 < timeout <= 120):
        raise SchedulerError("timeout 必须是 (0, 120] 秒的数字")
    clean = {
        "config_source": "cloud",
        "cloud_base_url": _validate_base_url(raw["cloud_base_url"]),
        "timeout": float(timeout),
    }
    if "watermark" in raw:
        clean["watermark"] = _clean_watermark(raw["watermark"])
    return clean


def load_startup_config(path=None):
    """读取 scheduler.json：新格式为云端启动配置，旧格式继续作为本地完整配置。"""
    raw = _read_config_json(path)
    if isinstance(raw, dict) and "config_source" in raw:
        return validate_cloud_bootstrap(raw)
    return validate_config(raw)


def fetch_runtime_config(bootstrap, cloud_factory=None, node_file=None, client=None):
    """从线上拉取调度配置与所选仓库运行定义，并在本地再次强校验。"""
    try:
        if client is None and cloud_factory is None:
            kwargs = dict(base_url=bootstrap["cloud_base_url"], timeout=bootstrap.get("timeout", 10.0))
            node = node_identity.load_node_credentials(node_file) if node_file else None
            if node:
                kwargs.update(node_id=node["node_id"], node_token=node["node_token"])
            client = CloudClient(**kwargs)
        elif client is None:
            client = cloud_factory(base_url=bootstrap["cloud_base_url"])
        payload = client.get_scheduler_runtime()
    except Exception as exc:  # noqa: BLE001
        raise RemoteConfigError(
            "读取云端 DM 调度配置失败：%s: %s" % (type(exc).__name__, exc)
        ) from None
    try:
        if not isinstance(payload, dict):
            raise ValueError("响应不是 JSON 对象")
        revision = payload.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ValueError("revision 必须是正整数")
        raw_cfg = payload.get("config")
        if not isinstance(raw_cfg, dict):
            raise ValueError("缺少 config 对象")
        if raw_cfg.get("version") == 2:
            # v2 多仓：config.warehouses 与 payload.warehouses 必须一一对应
            raw_whs = payload.get("warehouses")
            if not isinstance(raw_whs, list) or not raw_whs:
                raise ValueError("缺少 warehouses 数组")
            warehouse_map = {}
            for item in raw_whs:
                if not isinstance(item, dict):
                    raise ValueError("warehouses 含非对象项")
                code = item.get("code")
                if not isinstance(code, str) or code in warehouse_map:
                    raise ValueError("warehouses 缺少 code 或重复")
                warehouse_map[code] = item
            cfg = validate_business_config(raw_cfg, warehouses=warehouse_map)
            runtime_whs = registry.validate_warehouses(raw_whs)
            cfg_codes = sorted(w["code"] for w in cfg["warehouses"])
            rt_codes = sorted(w["code"] for w in runtime_whs)
            if cfg_codes != rt_codes:
                raise ValueError("warehouses 与 config.warehouses 不一致")
            runtime_wh = runtime_whs[0]
        else:
            raw_wh = payload.get("warehouse")
            if not isinstance(raw_wh, dict):
                raise ValueError("缺少 warehouse 对象")
            warehouse_map = {raw_wh.get("code"): raw_wh}
            cfg = validate_business_config(raw_cfg, warehouses=warehouse_map)
            runtime_whs = registry.validate_warehouses([raw_wh])
            runtime_wh = runtime_whs[0]
            if runtime_wh["code"] != cfg["warehouse"]:
                raise ValueError("warehouse.code 与 config.warehouse 不一致")
        updated_at = payload.get("updated_at")
        updated_by = payload.get("updated_by")
        if not isinstance(updated_at, str) or not updated_at.strip():
            raise ValueError("updated_at 必须是非空字符串")
        if updated_by is not None and not isinstance(updated_by, str):
            raise ValueError("updated_by 必须是字符串或 null")
    except (SchedulerError, registry.RegistryError, KeyError, TypeError, ValueError) as exc:
        raise RemoteConfigInvalid("云端 DM 调度配置非法：%s" % exc) from None
    cfg["cloud_base_url"] = bootstrap["cloud_base_url"]
    # 水位配置目前由本机启动配置（scheduler.json 的可选 watermark 块）下发，
    # 云端 scheduler-runtime 不需要新增字段；若云端配置自带 watermark 而本机
    # 启动配置未指定，则沿用云端值。本机显式配置优先，便于运维紧急关闭/调整。
    if bootstrap.get("watermark") is not None:
        cfg["watermark"] = bootstrap["watermark"]
    return {
        "config": cfg,
        "warehouse": runtime_wh,
        "warehouses": runtime_whs,
        "revision": revision,
        "updated_at": updated_at,
        "updated_by": updated_by,
    }


def resolve_execution_plan(path=None, cloud_factory=None, node_file=None):
    """解析配置来源：本地完整配置，或拉取云端配置并返回可执行的计划。"""
    startup = load_startup_config(path)
    if isinstance(startup, dict) and startup.get("config_source") == "cloud":
        remote = fetch_runtime_config(
            startup, cloud_factory=cloud_factory,
            node_file=(node_file or DEFAULT_NODE_FILE) if cloud_factory is None else None,
        )
        return {
            "config_source": "cloud",
            "config": remote["config"],
            "warehouse": remote["warehouse"],
            "warehouses": remote.get("warehouses") or [],
            "revision": remote["revision"],
            "updated_at": remote["updated_at"],
            "updated_by": remote["updated_by"],
        }
    return {
        "config_source": "local",
        "config": startup,
        "warehouse": None,
        "warehouses": [],
        "revision": None,
        "updated_at": None,
        "updated_by": None,
    }


class SchedulerLock:
    """跨进程非阻塞文件锁：计划任务重叠或手工运行撞车时，后到者直接跳过。"""

    def __init__(self, path=None):
        self.path = Path(path or DEFAULT_LOCK_FILE)
        self._fh = None
        self.acquired = False

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        self.acquired = True
        return True

    def release(self):
        fh = self._fh
        self._fh = None
        self.acquired = False
        if fh is None:
            return
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


def _write_state(state, state_path):
    path = Path(state_path or DEFAULT_STATE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _task_summary(task):
    keys = (
        "query_code", "warehouse_code", "status", "run_id", "expected_rows",
        "total_chunks", "duration_ms", "duplicate_apply", "apply_counts", "error",
    )
    return {key: task.get(key) for key in keys if task.get(key) is not None}


def _warehouse_binding(code, rt_map=None):
    """水位指纹所需的仓库绑定（schema/ds_id）；优先云端运行定义，其次本地注册表。"""
    item = (rt_map or {}).get(code)
    if not isinstance(item, dict):
        try:
            for candidate in registry.load_warehouses():
                if candidate.get("code") == code:
                    item = candidate
                    break
        except Exception:  # noqa: BLE001
            item = None
    if not isinstance(item, dict):
        return None, None
    return item.get("schema"), item.get("ds_id")


def _watermark_plan(wm_cfg, store, code, query_code, window_days, schedule_now, schedule_tz,
                    schedule_utc_offset, rt_map=None, snapshot=None, force_full=False):
    schema, ds_id = _warehouse_binding(code, rt_map)

    def _fingerprint():
        return watermark.fingerprint(
            query_code, code, schema, ds_id, window_days, schedule_utc_offset
        )

    return watermark.plan_window(
        wm_cfg, code, query_code, window_days, schedule_now, schedule_tz,
        schedule_utc_offset, fingerprint_fn=_fingerprint, store=store, snapshot=snapshot,
        force_full=force_full,
    )


def _watermark_state(plan):
    info = watermark.summarize_plan(plan)
    info["tracked"] = bool(plan.get("track"))
    info["watermark_after"] = None
    info["advanced"] = False
    return info


def _watermark_applied(query_state):
    """只有查询结果全部 applied 才算成功落账；failed / committed / pending / ok 都不推进。"""
    results = query_state.get("results") or []
    return bool(results) and all(task.get("status") == "applied" for task in results)


def _commit_watermark(store, plan, query_state, applied_at):
    """成功落账后推进水位；写状态失败不回滚已落账数据，本次不推进、下轮按旧水位安全重放。"""
    info = query_state.get("watermark")
    if not plan.get("track") or info is None:
        return
    try:
        entry = store.record_success(
            plan,
            run_ids=[task.get("run_id") for task in (query_state.get("results") or [])],
            applied_at=applied_at,
        )
    except Exception as exc:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(exc).__name__, exc)
        return
    if entry is not None:
        info["advanced"] = True
        info["watermark_after"] = entry["watermark_epoch"]
        info["last_full_epoch"] = entry.get("last_full_epoch")


def _execute_scheduled_v2(cfg, schedule_now, now_text, runner_fn=None, cloud_factory=None,
                          logger=None, lock_path=None, state_path=None, runtime_warehouses=None,
                          provenance=None, sleep_fn=None, work_budget_seconds=240,
                          node_file=None, node_client=None, lease_heartbeat_seconds=None,
                          profile_resolver=None, legacy=False, force_full=False,
                          watermark_state_path=None):
    """v2 多仓调度：每个 5 分钟 tick 只跑本 tick 到期的仓/数据集，相位错峰，失败指数退避。"""
    runner_fn = runner_fn or runner.run_sync
    cloud_factory = cloud_factory or CloudClient
    sleep_fn = sleep_fn or time.sleep
    log = logger or get_logger()
    codes = [w["code"] for w in cfg["warehouses"]]
    active_codes = [
        w["code"] for w in cfg["warehouses"]
        if w.get("enabled") and in_active_window(schedule_now, w["active_start"], w["active_end"])
    ]
    base = {
        "generated_at": now_text,
        "enabled": cfg["enabled"],
        "warehouse": None,
        "warehouses": codes,
        "phase_count": cfg["phase_count"],
        "active_window": None,
        "schedule_utc_offset": cfg["schedule_utc_offset"],
        "schedule_now": _time_text(schedule_now),
        "active_now": bool(active_codes),
        "config_source": (provenance or {}).get("config_source", "local"),
    }
    if provenance and provenance.get("revision") is not None:
        base["config_revision"] = provenance.get("revision")
        base["config_updated_at"] = provenance.get("updated_at")
        base["config_updated_by"] = provenance.get("updated_by")
    if not cfg["enabled"]:
        return dict(base, status="disabled")
    if not active_codes:
        return dict(base, status="outside_active_window")
    lock = SchedulerLock(lock_path or DEFAULT_LOCK_FILE)
    if not lock.acquire():
        return dict(base, status="already_running")
    started_monotonic = time.monotonic()
    wm_cfg = watermark.effective_config(cfg.get("watermark"))
    wm_store = watermark.WatermarkStore(
        watermark_state_path or watermark.default_state_path(state_path)
    )
    schedule_tz = _offset_timezone(cfg["schedule_utc_offset"])
    state = dict(
        base, status="failed", started_at=now_text, finished_at=None, duration_ms=None,
        queries=[], skipped=[], error=None, datadrive_profile=None,
    )
    renewer = None
    cloud = node_client
    backoff_path = Path(state_path or DEFAULT_STATE_FILE).with_name("scheduler_backoff_v2.json")
    try:
        try:
            profile = (profile_resolver or dd.resolve_datadrive_profile)()
        except dd.ProfileError as exc:
            state["error"] = redact_text(exc)
            state["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
            state["finished_at"] = _time_text(
                schedule_now + dt.timedelta(milliseconds=state["duration_ms"])
            )
            _write_state(state, state_path or DEFAULT_STATE_FILE)
            log_event(log, logging.ERROR, "scheduler.profile_invalid",
                      status=state["status"], error=state["error"])
            return state
        profile_meta = (
            profile.observable()
            if profile is not None
            else {"id": None, "mode": "legacy"}
        )
        state["datadrive_profile"] = profile_meta
        log_event(
            log, logging.INFO, "scheduler.start", warehouses=",".join(codes), now=now_text,
            schedule_now=_time_text(schedule_now), phase_count=cfg["phase_count"],
            workers=cfg["workers"], datadrive_profile=profile_meta.get("id") or "legacy",
        )
        try:
            backoff = json.loads(backoff_path.read_text(encoding="utf-8"))
            if not isinstance(backoff, dict):
                backoff = {}
        except (OSError, ValueError):
            backoff = {}
        tasks = plan_due_tasks(cfg, schedule_now, work_budget_seconds)
        rt_map = {w["code"]: w for w in (runtime_warehouses or [])
                  if isinstance(w, dict) and w.get("code")}
        cloud_error = None
        if cloud is None:
            try:
                cloud = cloud_factory(base_url=cfg["cloud_base_url"])
            except Exception as exc:  # noqa: BLE001
                cloud_error = "%s: %s" % (type(exc).__name__, exc)
                log_event(log, logging.ERROR, "scheduler.cloud_init_failed", error=cloud_error)

        # ---- 执行节点租约：与单仓路径一致，多仓执行前先取得租约 ----
        if cloud_error is None and not legacy and _node_capable(cloud):
            cloud, renewer, lease_info, lease_error = _acquire_lease(
                cloud, cfg, provenance, node_file, node_client, lease_heartbeat_seconds, log
            )
            if lease_error is not None:
                cloud_error = lease_error
                state["lease"] = lease_info
            elif lease_info is not None and not lease_info.get("granted"):
                return _lease_skipped_state(
                    state, lease_info, schedule_now, started_monotonic, state_path, log
                )
            elif lease_info is not None:
                state["lease"] = lease_info
        # 同一仓的到期任务（发运→入库）仍按顺序执行，失败后本 tick 不再打该仓；
        # 不同仓按相位释放后并发执行，并发上限 = cfg["workers"]（自限默认 2）。
        # 旧实现逐任务串行：08:05 首轮 20 个任务要顺序累加耗时，极易超过 240 秒预算。
        groups = []            # [(release_after_seconds, warehouse_code, [(task_index, task), ...])]
        group_pos = {}
        for idx, task in enumerate(tasks):
            code = task["warehouse_code"]
            if code not in group_pos:
                group_pos[code] = len(groups)
                groups.append((float(task["release_after_seconds"]), code, []))
            groups[group_pos[code]][2].append((idx, task))

        def _plan_for(code, task):
            return _watermark_plan(
                wm_cfg, wm_store, code, task["query_code"], task["window_days"],
                schedule_now, schedule_tz, cfg["schedule_utc_offset"], rt_map=rt_map,
                force_full=force_full,
            )

        def _new_query_state(code, task, plan=None):
            days = task["window_days"]
            plan = plan if plan is not None else _plan_for(code, task)
            return {
                "warehouse_code": code, "query_code": task["query_code"], "kind": task["kind"],
                "window_days": days,
                "window_start": plan["window_start"],
                "window_end": plan["window_end"],
                "status": "failed", "tasks": 0, "ok": 0, "failed": 0,
                "results": [], "error": None,
                "watermark": _watermark_state(plan),
            }

        def _run_warehouse_group(code, group):
            """跑一个仓在本 tick 的到期任务；返回 (该仓是否全 ok, [(idx, query_state)], [(idx, skipped)])。"""
            local_ok = True
            queries_out, skipped_out = [], []
            blocked = backoff.get(code)
            if isinstance(blocked, dict) and str(blocked.get("until") or "") > now_text:
                for idx, task in group:
                    skipped_out.append((idx, {
                        "warehouse_code": code, "query_code": task["query_code"],
                        "reason": "backoff", "until": blocked.get("until"),
                    }))
                return True, queries_out, skipped_out
            for pos, (idx, task) in enumerate(group):
                kind = task["kind"]
                plan = _plan_for(code, task)
                query_state = _new_query_state(code, task, plan)
                if cloud_error is not None:
                    query_state["error"] = cloud_error
                    local_ok = False
                    queries_out.append((idx, query_state))
                    continue
                lease_lost = renewer.error() if renewer is not None else None
                if lease_lost:
                    query_state["error"] = "执行租约已失效：" + lease_lost
                    local_ok = False
                    log_event(log, logging.ERROR, "scheduler.query_skipped", query=task["query_code"],
                              warehouse=code, error=query_state["error"])
                else:
                    try:
                        run_kwargs = dict(
                            query_codes=[task["query_code"]], warehouse_codes=[code],
                            window_start=query_state["window_start"], window_end=now_text,
                            workers=cfg["workers"], apply=True, cloud=cloud, now=schedule_now,
                            schedule_utc_offset=cfg["schedule_utc_offset"],
                            datadrive_profile=profile,
                        )
                        if code in rt_map:
                            run_kwargs["warehouse_definitions"] = [rt_map[code]]
                        result = runner_fn(**run_kwargs)
                        summary = result.get("summary") or {}
                        summary_tasks = result.get("tasks") or []
                        query_state["tasks"] = int(summary.get("tasks", len(summary_tasks)))
                        query_state["ok"] = int(summary.get("ok", 0))
                        query_state["failed"] = int(summary.get("failed", 0))
                        query_state["results"] = [_task_summary(t) for t in summary_tasks]
                        ok_here = (
                            query_state["tasks"] > 0
                            and query_state["failed"] == 0
                            and query_state["ok"] == query_state["tasks"]
                        )
                        query_state["status"] = "ok" if ok_here else "failed"
                        if not ok_here:
                            local_ok = False
                        if ok_here and _watermark_applied(query_state):
                            _commit_watermark(wm_store, plan, query_state, now_text)
                        for t in query_state["results"]:
                            log_event(
                                log, logging.INFO if ok_here else logging.ERROR, "scheduler.query_done",
                                query=task["query_code"], warehouse=code, status=t.get("status"),
                                run_id=t.get("run_id"), rows=t.get("expected_rows"),
                                duration_ms=t.get("duration_ms"), error=t.get("error"),
                            )
                        if plan.get("track"):
                            log_event(
                                log, logging.INFO, "scheduler.watermark",
                                query=task["query_code"], warehouse=code,
                                mode=plan["mode"], reason=plan["reason"],
                                window_start=query_state["window_start"],
                                window_end=query_state["window_end"],
                                advanced=query_state["watermark"].get("advanced"),
                                error=query_state["watermark"].get("error"),
                            )
                    except Exception as exc:  # noqa: BLE001
                        query_state["error"] = "%s: %s" % (type(exc).__name__, exc)
                        local_ok = False
                        log_event(log, logging.ERROR, "scheduler.query_failed", query=task["query_code"],
                                  warehouse=code, error=query_state["error"])
                queries_out.append((idx, query_state))
                if query_state["status"] == "ok":
                    backoff.pop(code, None)
                else:
                    fails = int((backoff.get(code) or {}).get("failures") or 0) + 1
                    minutes = min(60, 5 * (2 ** (fails - 1)))
                    backoff[code] = {
                        "failures": fails,
                        "until": _time_text(schedule_now + dt.timedelta(minutes=minutes)),
                        "query_code": task["query_code"],
                    }
                    log_event(log, logging.WARNING, "scheduler.backoff", warehouse=code,
                              failures=fails, until=backoff[code]["until"])
                    # 同仓后续任务本 tick 直接跳过（不发请求）；与旧逐任务实现语义一致。
                    for rest_idx, rest_task in group[pos + 1:]:
                        skipped_out.append((rest_idx, {
                            "warehouse_code": code, "query_code": rest_task["query_code"],
                            "reason": "backoff", "until": backoff[code]["until"],
                        }))
                    break
            return local_ok, queries_out, skipped_out

        all_ok = True
        queries_by_idx, skipped_by_idx = {}, {}
        pending = []
        workers_cap = max(1, int(cfg.get("workers") or 1))
        with ThreadPoolExecutor(max_workers=workers_cap, thread_name_prefix="dm-sched") as pool:
            for release, code, group in groups:
                wait = release - (time.monotonic() - started_monotonic)
                if wait > 0:
                    sleep_fn(wait)
                pending.append((code, group, pool.submit(_run_warehouse_group, code, group)))
            for code, group, fut in pending:
                try:
                    ok_here, queries_out, skipped_out = fut.result()
                except Exception as exc:  # noqa: BLE001
                    ok_here = False
                    queries_out, skipped_out = [], []
                    for idx, task in group:
                        qs = _new_query_state(code, task)
                        qs["error"] = "%s: %s" % (type(exc).__name__, exc)
                        queries_out.append((idx, qs))
                if not ok_here:
                    all_ok = False
                for idx, qs in queries_out:
                    queries_by_idx[idx] = qs
                for idx, skipped_item in skipped_out:
                    skipped_by_idx[idx] = skipped_item
        state["queries"] = [queries_by_idx[i] for i in sorted(queries_by_idx)]
        state["skipped"] = [skipped_by_idx[i] for i in sorted(skipped_by_idx)]
        try:
            _write_state({k: v for k, v in backoff.items() if k in codes}, backoff_path)
        except OSError:
            pass
        if cloud_error is not None:
            state["status"] = "failed"
            state["error"] = cloud_error
        elif not state["queries"]:
            state["status"] = "idle"
        elif all_ok:
            state["status"] = "ok"
        else:
            state["status"] = "failed"
        state["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
        state["finished_at"] = _time_text(schedule_now + dt.timedelta(milliseconds=state["duration_ms"]))
        if renewer is not None:
            _finish_lease(state, cloud, renewer, log)
        _write_state(state, state_path or DEFAULT_STATE_FILE)
        log_event(log, logging.INFO if state["status"] in ("ok", "idle") else logging.ERROR,
                  "scheduler.done", status=state["status"], duration_ms=state["duration_ms"],
                  queries=len(state["queries"]), skipped=len(state["skipped"]))
        return state
    finally:
        if renewer is not None and not renewer.released:
            renewer.stop()
            try:
                if cloud is not None:
                    cloud.release_lease(renewer.token)
            except Exception:  # noqa: BLE001
                pass
        lock.release()


class _LeaseRenewer:
    """后台心跳续租：独立于查询执行，网络抖动时可重试，失租后阻止后续查询。"""

    def __init__(self, client, token, config_revision, interval=None, logger=None):
        self.client = client
        self.token = token
        self.config_revision = config_revision
        self.interval = max(0.05, float(interval or LEASE_HEARTBEAT_SECONDS))
        self.log = logger or get_logger()
        self.renewed_count = 0
        self._lost = False
        self._last_error = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._stopped = False
        self.released = False

    def start(self):
        if self._thread is not None:
            return

        def loop():
            while not self._stop_event.wait(self.interval):
                self.renew_once()

        self._thread = threading.Thread(target=loop, name="dm-lease-heartbeat", daemon=True)
        self._thread.start()

    def renew_once(self):
        try:
            result = self.client.renew_lease(self.token, self.config_revision)
        except Exception as exc:  # noqa: BLE001
            message = "%s: %s" % (type(exc).__name__, exc)
            with self._lock:
                self._last_error = message
                if getattr(exc, "status", None) in (401, 403, 409):
                    self._lost = True
            log_event(self.log, logging.WARNING, "scheduler.lease_renew_failed", error=message)
            return False
        if not isinstance(result, dict) or not result.get("granted"):
            reason = result.get("reason") if isinstance(result, dict) else "invalid_response"
            message = "租约续期被拒绝：%s" % reason
            with self._lock:
                self._last_error = message
                self._lost = True
            log_event(self.log, logging.WARNING, "scheduler.lease_lost", reason=reason)
            return False
        with self._lock:
            self.renewed_count += 1
            self._last_error = None
            new_token = result.get("lease_token")
            if isinstance(new_token, str) and new_token and new_token != self.token:
                # 网络抖动导致旧租约过期后重新获得租约：云端会签发新 token，需同步更新。
                self.token = new_token
                try:
                    self.client.lease_token = new_token
                except Exception:  # noqa: BLE001
                    pass
        return True

    def error(self):
        with self._lock:
            return self._last_error if self._lost else None

    def last_error(self):
        with self._lock:
            return self._last_error

    def stop(self):
        self._stop_event.set()
        self._stopped = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._thread = None


def _node_capable(client):
    return callable(getattr(client, "claim_lease", None)) and callable(getattr(client, "renew_lease", None))


def _acquire_lease(cloud, cfg, provenance, node_file, node_client, lease_heartbeat_seconds, log):
    """申请执行节点租约；返回 (cloud, renewer, lease_info, error)。

    - 获授权：lease_info.granted=True，renewer 已启动；
    - 未获授权：lease_info.granted=False + reason（待命/配置变化/停用）；
    - 失败：error 为错误文本，lease_info={"granted": False, "error": error}。
    """
    try:
        credentials = node_identity.load_node_credentials(node_file)
        if node_client is None:
            if credentials is None:
                credentials = node_identity.ensure_node_credentials(cloud, node_file)
            if isinstance(cloud, CloudClient):
                # 注册用的是全局令牌客户端；取得节点身份后切换为节点凭据客户端。
                cloud = CloudClient(
                    base_url=cfg["cloud_base_url"],
                    timeout=getattr(cloud, "timeout", 10.0),
                    node_id=credentials["node_id"],
                    node_token=credentials["node_token"],
                )
        node_id = getattr(cloud, "node_id", None) or (credentials or {}).get("node_id")
        revision = (provenance or {}).get("revision")
        claim_payload = {
            "active": True,
            "config_revision": int(revision) if revision is not None else 0,
        }
        try:
            lease_resp = cloud.claim_lease(claim_payload)
        except Exception as exc:  # noqa: BLE001
            raise SchedulerError("申请执行租约失败：%s: %s" % (type(exc).__name__, exc)) from None
        if not isinstance(lease_resp, dict):
            raise SchedulerError("申请执行租约失败：云端响应格式错误")
        if not lease_resp.get("granted"):
            reason = str(lease_resp.get("reason") or "not_granted")
            lease_info = {
                "granted": False,
                "reason": reason,
                "owner_node_id": lease_resp.get("owner_node_id"),
                "config_revision": lease_resp.get("config_revision"),
                "expires_at": lease_resp.get("expires_at"),
                "node_id": node_id,
            }
            return cloud, None, lease_info, None
        token = lease_resp.get("lease_token")
        if not isinstance(token, str) or not token:
            raise SchedulerError("申请执行租约失败：云端未返回 lease_token")
        cloud.lease_token = token
        lease_revision = lease_resp.get("config_revision", claim_payload["config_revision"])
        lease_info = {
            "granted": True,
            "node_id": node_id,
            "owner_node_id": lease_resp.get("owner_node_id") or node_id,
            "config_revision": lease_revision,
            "expires_at": lease_resp.get("expires_at"),
            "expires_at_ts": lease_resp.get("expires_at_ts"),
            "renewed": bool(lease_resp.get("renewed")),
        }
        renewer = _LeaseRenewer(cloud, token, lease_revision, lease_heartbeat_seconds, log)
        renewer.start()
        log_event(
            log, logging.INFO, "scheduler.lease_acquired", node_id=node_id,
            owner_node_id=lease_info["owner_node_id"],
            config_revision=lease_revision, expires_at=lease_info.get("expires_at"),
            renewed=lease_info["renewed"],
        )
        return cloud, renewer, lease_info, None
    except Exception as exc:  # noqa: BLE001
        error = str(exc) if isinstance(exc, SchedulerError) else "%s: %s" % (type(exc).__name__, exc)
        log_event(log, logging.ERROR, "scheduler.lease_failed", error=error)
        return cloud, None, {"granted": False, "error": error}, error


def _lease_skipped_state(state, lease_info, schedule_now, started_monotonic, state_path, log):
    reason = lease_info.get("reason")
    status = {
        "disabled": "disabled",
        "inactive": "disabled",
        "config_changed": "config_changed",
    }.get(reason, "standby")
    state["status"] = status
    state["lease"] = lease_info
    state["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
    state["finished_at"] = _time_text(schedule_now + dt.timedelta(milliseconds=state["duration_ms"]))
    if status == "config_changed":
        state["error"] = "云端调度配置版本与本轮不一致，等待下一轮重取"
    elif status == "disabled":
        state["error"] = "云端调度未启用或本机已停用"
    else:
        state["error"] = "当前由其他节点执行或等待租约，本节点待命"
    _write_state(state, state_path or DEFAULT_STATE_FILE)
    log_event(
        log, logging.INFO, "scheduler.lease_skipped", status=status, reason=reason,
        owner_node_id=lease_info.get("owner_node_id"), node_id=lease_info.get("node_id"),
    )
    return state


def _finish_lease(state, cloud, renewer, log):
    renewer.stop()
    lease = state.setdefault("lease", {})
    lease["renewed_count"] = renewer.renewed_count
    lease["last_error"] = renewer.last_error()
    if callable(getattr(cloud, "report_node_result", None)):
        report_status = "ok" if state.get("status") in ("ok", "idle") else "failed"
        report_error = state.get("error")
        if not report_error and report_status == "failed":
            for query in state.get("queries") or []:
                if query.get("error"):
                    report_error = query["error"]
                    break
            if not report_error:
                report_error = "部分查询失败"
        try:
            cloud.report_node_result(report_status, error=report_error)
        except Exception as exc:  # noqa: BLE001
            log_event(log, logging.WARNING, "scheduler.node_report_failed",
                      error="%s: %s" % (type(exc).__name__, exc))
    try:
        released = cloud.release_lease(renewer.token)
        lease["released"] = bool(isinstance(released, dict) and released.get("released"))
    except Exception as exc:  # noqa: BLE001
        lease["released"] = False
        lease["release_error"] = "%s: %s" % (type(exc).__name__, exc)
        log_event(log, logging.WARNING, "scheduler.lease_release_failed",
                  error=lease["release_error"])
    renewer.released = True


def execute_scheduled(cfg, now=None, runner_fn=None, cloud_factory=None, logger=None,
                      lock_path=None, state_path=None, runtime_warehouse=None, provenance=None,
                      runtime_warehouses=None, sleep_fn=None, work_budget_seconds=240,
                      node_file=None, node_client=None, lease_heartbeat_seconds=None,
                      profile_resolver=None, legacy=False, force_full=False,
                      watermark_state_path=None):
    """按已校验配置执行一次调度检查/运行，返回写入状态文件的摘要字典。"""
    now_dt = normalize_now(now)
    schedule_tz = _offset_timezone(cfg["schedule_utc_offset"])
    schedule_now = now_dt.astimezone(schedule_tz).replace(tzinfo=None)
    # 取数窗口、run_id/批次窗口与云端台账都使用运行时间段时区的本地时间，
    # 与手工演练（JST）保持一致；否则本机 CST 的窗口截止会早于已落账的 JST 截止。
    now_text = _time_text(schedule_now)
    if cfg.get("version") == 2:
        return _execute_scheduled_v2(
            cfg, schedule_now, now_text, runner_fn=runner_fn, cloud_factory=cloud_factory,
            logger=logger, lock_path=lock_path, state_path=state_path,
            runtime_warehouses=runtime_warehouses, provenance=provenance,
            sleep_fn=sleep_fn, work_budget_seconds=work_budget_seconds,
            node_file=node_file, node_client=node_client,
            lease_heartbeat_seconds=lease_heartbeat_seconds,
            profile_resolver=profile_resolver, legacy=legacy, force_full=force_full,
            watermark_state_path=watermark_state_path,
        )
    active_now = in_active_window(schedule_now, cfg["active_start"], cfg["active_end"])
    base = {
        "generated_at": now_text,
        "enabled": cfg["enabled"],
        "warehouse": cfg["warehouse"],
        "active_window": {"start": cfg["active_start"], "end": cfg["active_end"]},
        "schedule_utc_offset": cfg["schedule_utc_offset"],
        "schedule_now": _time_text(schedule_now),
        "active_now": active_now,
        "config_source": (provenance or {}).get("config_source", "local"),
    }
    if provenance and provenance.get("revision") is not None:
        base["config_revision"] = provenance.get("revision")
        base["config_updated_at"] = provenance.get("updated_at")
        base["config_updated_by"] = provenance.get("updated_by")
    if not cfg["enabled"]:
        return dict(base, status="disabled")
    if not active_now:
        return dict(base, status="outside_active_window")

    runner_fn = runner_fn or runner.run_sync
    cloud_factory = cloud_factory or CloudClient
    log = logger or get_logger()
    lock = SchedulerLock(lock_path or DEFAULT_LOCK_FILE)
    if not lock.acquire():
        log_event(log, logging.INFO, "scheduler.skipped", reason="already_running", now=now_text)
        return dict(base, status="already_running")
    started_monotonic = time.monotonic()
    wm_cfg = watermark.effective_config(cfg.get("watermark"))
    wm_store = watermark.WatermarkStore(
        watermark_state_path or watermark.default_state_path(state_path)
    )
    rt_map = {}
    if isinstance(runtime_warehouse, dict) and runtime_warehouse.get("code") == cfg["warehouse"]:
        rt_map[cfg["warehouse"]] = runtime_warehouse
    state = dict(
        base, status="failed", started_at=now_text, finished_at=None, duration_ms=None,
        queries=[], error=None, datadrive_profile=None,
    )
    renewer = None
    cloud = node_client
    try:
        try:
            profile = (profile_resolver or dd.resolve_datadrive_profile)()
        except dd.ProfileError as exc:
            state["error"] = redact_text(exc)
            state["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
            state["finished_at"] = _time_text(
                schedule_now + dt.timedelta(milliseconds=state["duration_ms"])
            )
            _write_state(state, state_path or DEFAULT_STATE_FILE)
            log_event(log, logging.ERROR, "scheduler.profile_invalid",
                      status=state["status"], error=state["error"])
            return state
        profile_meta = (
            profile.observable()
            if profile is not None
            else {"id": None, "mode": "legacy"}
        )
        state["datadrive_profile"] = profile_meta
        log_event(
            log, logging.INFO, "scheduler.start", warehouse=cfg["warehouse"], now=now_text,
            schedule_now=_time_text(schedule_now),
            active_window="%s-%s" % (cfg["active_start"], cfg["active_end"]),
            rolling_days=json.dumps(cfg["rolling_days"], ensure_ascii=False, sort_keys=True),
            workers=cfg["workers"],
            datadrive_profile=profile_meta.get("id") or "legacy",
        )
        cloud_error = None
        if cloud is None:
            try:
                cloud = cloud_factory(base_url=cfg["cloud_base_url"])
            except Exception as exc:  # noqa: BLE001
                cloud_error = "%s: %s" % (type(exc).__name__, exc)
                log_event(log, logging.ERROR, "scheduler.cloud_init_failed", error=cloud_error)

        # ---- 执行节点租约：支持新节点协议的客户端先注册/取得租约，再取数落账 ----
        if cloud_error is None and not legacy and _node_capable(cloud):
            cloud, renewer, lease_info, lease_error = _acquire_lease(
                cloud, cfg, provenance, node_file, node_client, lease_heartbeat_seconds, log
            )
            if lease_error is not None:
                cloud_error = lease_error
                state["lease"] = lease_info
            elif lease_info is not None and not lease_info.get("granted"):
                return _lease_skipped_state(
                    state, lease_info, schedule_now, started_monotonic, state_path, log
                )
            elif lease_info is not None:
                state["lease"] = lease_info

        all_ok = cloud_error is None
        for code, days in cfg["rolling_days"].items():
            plan = _watermark_plan(
                wm_cfg, wm_store, cfg["warehouse"], code, days, schedule_now, schedule_tz,
                cfg["schedule_utc_offset"], rt_map=rt_map, force_full=force_full,
            )
            start_text = plan["window_start"]
            end_text = plan["window_end"]
            query_state = {
                "query_code": code, "window_days": days,
                "window_start": start_text, "window_end": end_text,
                "status": "failed", "tasks": 0, "ok": 0, "failed": 0,
                "results": [], "error": None,
                "watermark": _watermark_state(plan),
            }
            if cloud_error is not None:
                query_state["error"] = cloud_error
                all_ok = False
                state["queries"].append(query_state)
                continue
            lease_lost = renewer.error() if renewer is not None else None
            if lease_lost:
                query_state["error"] = "执行租约已失效：" + lease_lost
                all_ok = False
                log_event(log, logging.ERROR, "scheduler.query_skipped", query=code,
                          warehouse=cfg["warehouse"], error=query_state["error"])
                state["queries"].append(query_state)
                continue
            try:
                run_kwargs = dict(
                    query_codes=[code], warehouse_codes=[cfg["warehouse"]],
                    window_start=start_text, window_end=end_text,
                    workers=cfg["workers"], apply=True, cloud=cloud, now=schedule_now,
                    schedule_utc_offset=cfg["schedule_utc_offset"],
                    datadrive_profile=profile,
                )
                if runtime_warehouse is not None:
                    run_kwargs["warehouse_definitions"] = [runtime_warehouse]
                result = runner_fn(**run_kwargs)
                summary = result.get("summary") or {}
                tasks = result.get("tasks") or []
                query_state["tasks"] = int(summary.get("tasks", len(tasks)))
                query_state["ok"] = int(summary.get("ok", 0))
                query_state["failed"] = int(summary.get("failed", 0))
                query_state["results"] = [_task_summary(task) for task in tasks]
                ok_here = (
                    query_state["tasks"] > 0
                    and query_state["failed"] == 0
                    and query_state["ok"] == query_state["tasks"]
                )
                query_state["status"] = "ok" if ok_here else "failed"
                if not ok_here:
                    all_ok = False
                if ok_here and _watermark_applied(query_state):
                    _commit_watermark(wm_store, plan, query_state, now_text)
                for task in query_state["results"]:
                    log_event(
                        log, logging.INFO if ok_here else logging.ERROR, "scheduler.query_done",
                        query=code, warehouse=cfg["warehouse"], status=task.get("status"),
                        run_id=task.get("run_id"), rows=task.get("expected_rows"),
                        duration_ms=task.get("duration_ms"), error=task.get("error"),
                    )
                if plan.get("track"):
                    log_event(
                        log, logging.INFO, "scheduler.watermark",
                        query=code, warehouse=cfg["warehouse"], mode=plan["mode"],
                        reason=plan["reason"], window_start=start_text, window_end=end_text,
                        advanced=query_state["watermark"].get("advanced"),
                        error=query_state["watermark"].get("error"),
                    )
            except Exception as exc:  # noqa: BLE001
                query_state["error"] = "%s: %s" % (type(exc).__name__, exc)
                all_ok = False
                log_event(log, logging.ERROR, "scheduler.query_failed", query=code,
                          warehouse=cfg["warehouse"], error=query_state["error"])
            state["queries"].append(query_state)

        state["status"] = "ok" if all_ok else "failed"
        state["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
        state["finished_at"] = _time_text(schedule_now + dt.timedelta(milliseconds=state["duration_ms"]))
        if cloud_error is not None:
            state["error"] = cloud_error
        if renewer is not None:
            _finish_lease(state, cloud, renewer, log)
        _write_state(state, state_path or DEFAULT_STATE_FILE)
        log_event(log, logging.INFO if all_ok else logging.ERROR, "scheduler.done",
                  status=state["status"], duration_ms=state["duration_ms"],
                  queries=len(state["queries"]))
        return state
    finally:
        if renewer is not None and not renewer.released:
            renewer.stop()
            try:
                if cloud is not None:
                    cloud.release_lease(renewer.token)
            except Exception:  # noqa: BLE001
                pass
        lock.release()


def _remote_error_state(exc, now, state_path, log):
    now_dt = normalize_now(now)
    state = {
        "generated_at": _time_text(now_dt.astimezone().replace(tzinfo=None)),
        "enabled": None,
        "warehouse": None,
        "config_source": "cloud",
        "status": "config_unavailable" if isinstance(exc, RemoteConfigError) else "config_invalid",
        "error": str(exc),
        "queries": [],
    }
    _write_state(state, state_path or DEFAULT_STATE_FILE)
    log_event(log, logging.ERROR, "scheduler.config_fetch_failed",
              status=state["status"], error=state["error"])
    return state


def run_scheduled(config_path=None, now=None, runner_fn=None, cloud_factory=None,
                  logger=None, lock_path=None, state_path=None, node_file=None,
                  lease_heartbeat_seconds=None, profile_resolver=None, legacy=False,
                  force_full=False, watermark_state_path=None):
    """调度入口。

    生产默认走节点租约协议：本机没有 ``logs/node.json`` 时先用全局令牌注册一次，
    随后用节点凭据读取运行配置、申请租约并取数落账。旧的全局令牌单机流程仅保留给
    未实现节点协议的测试/旧客户端（传入自定义 cloud_factory）兼容使用。
    """
    log = logger or get_logger()
    node_file_path = Path(node_file) if node_file is not None else DEFAULT_NODE_FILE
    use_node_flow = (not legacy) and (cloud_factory is None or node_file is not None)
    if not use_node_flow:
        cloud_factory = cloud_factory or CloudClient
        try:
            plan = resolve_execution_plan(config_path, cloud_factory=cloud_factory)
        except (RemoteConfigError, RemoteConfigInvalid) as exc:
            return _remote_error_state(exc, now, state_path, log)
        return execute_scheduled(
            plan["config"], now=now, runner_fn=runner_fn, cloud_factory=cloud_factory,
            logger=logger, lock_path=lock_path, state_path=state_path,
            runtime_warehouse=plan["warehouse"], provenance=plan,
            runtime_warehouses=plan.get("warehouses") or [],
            profile_resolver=profile_resolver, legacy=legacy, force_full=force_full,
            watermark_state_path=watermark_state_path,
        )

    node_client = None
    try:
        startup = load_startup_config(config_path)

        def make_client(**kwargs):
            if cloud_factory is None:
                return CloudClient(
                    base_url=startup["cloud_base_url"], timeout=startup.get("timeout", 10.0), **kwargs
                )
            return cloud_factory(base_url=startup["cloud_base_url"], **kwargs)

        creds = node_identity.load_node_credentials(node_file_path)
        if creds is None:
            try:
                creds = node_identity.ensure_node_credentials(make_client(), node_file_path)
            except Exception as exc:  # noqa: BLE001
                raise RemoteConfigError("注册执行节点失败：%s" % exc) from None
        node_client = make_client(node_id=creds["node_id"], node_token=creds["node_token"])
        if isinstance(startup, dict) and startup.get("config_source") == "cloud":
            remote = fetch_runtime_config(startup, client=node_client)
            plan = {
                "config_source": "cloud",
                "config": remote["config"],
                "warehouse": remote["warehouse"],
                "warehouses": remote.get("warehouses") or [],
                "revision": remote["revision"],
                "updated_at": remote["updated_at"],
                "updated_by": remote["updated_by"],
            }
        else:
            plan = {
                "config_source": "local",
                "config": startup,
                "warehouse": None,
                "warehouses": [],
                "revision": None,
                "updated_at": None,
                "updated_by": None,
            }
    except (RemoteConfigError, RemoteConfigInvalid) as exc:
        return _remote_error_state(exc, now, state_path, log)
    return execute_scheduled(
        plan["config"], now=now, runner_fn=runner_fn, cloud_factory=cloud_factory,
        logger=logger, lock_path=lock_path, state_path=state_path,
        runtime_warehouse=plan["warehouse"], provenance=plan,
        runtime_warehouses=plan.get("warehouses") or [],
        node_file=node_file_path, node_client=node_client,
        lease_heartbeat_seconds=lease_heartbeat_seconds,
        profile_resolver=profile_resolver,
        force_full=force_full, watermark_state_path=watermark_state_path,
    )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m tools.dm_sync.scheduler",
        description="DM 同步定时执行器：由 Windows 计划任务每 5 分钟触发，按 scheduler.json 执行",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    p_check = sub.add_parser("check", help="检查调度配置与当前是否处于运行时间段（云端模式只读取配置，不同步）")
    p_check.add_argument("--config", default=str(DEFAULT_CONFIG_FILE), help="调度配置路径")
    p_check.add_argument("--verbose", action="store_true", help="输出 DEBUG 级日志（仅 run 生效）")
    p_check.add_argument("--legacy", action="store_true", help="旧后端单机兼容模式（不注册执行节点/不申请租约）")
    p_check.add_argument("--full", dest="full_replay", action="store_true",
                         help="假设并展示下一轮强制整窗重放（不改状态文件）")

    p_run = sub.add_parser("run", help="在运行时间段内按 rolling_days 逐查询同步并增量落账")
    p_run.add_argument("--config", default=str(DEFAULT_CONFIG_FILE), help="调度配置路径")
    p_run.add_argument("--verbose", action="store_true", help="输出 DEBUG 级日志")
    p_run.add_argument("--legacy", action="store_true", help="旧后端单机兼容模式（不注册执行节点/不申请租约）")
    p_run.add_argument("--full", dest="full_replay", action="store_true",
                       help="忽略增量水位，本次按整窗重放并刷新水位；下一轮恢复按配置增量")
    return parser


def _cmd_check(args):
    plan = resolve_execution_plan(
        args.config, cloud_factory=CloudClient if args.legacy else None,
    )
    cfg = plan["config"]
    force_full = bool(getattr(args, "full_replay", False))
    now = normalize_now()
    local_now = now.astimezone().replace(tzinfo=None)
    schedule_tz = _offset_timezone(cfg["schedule_utc_offset"])
    schedule_now = now.astimezone(schedule_tz).replace(tzinfo=None)
    wm_cfg = watermark.effective_config(cfg.get("watermark"))
    wm_store = watermark.WatermarkStore(watermark.default_state_path())
    wm_snapshot = wm_store.read_snapshot(create_lock=False) if wm_cfg["enabled"] else None
    rt_map = {}
    for item in plan.get("warehouses") or []:
        if isinstance(item, dict) and item.get("code"):
            rt_map[item["code"]] = item
    single = plan.get("warehouse")
    if isinstance(single, dict) and single.get("code"):
        rt_map[single["code"]] = single

    def _wm_info(code, query_code, days):
        wm_plan = _watermark_plan(
            wm_cfg, wm_store, code, query_code, days, schedule_now, schedule_tz,
            cfg["schedule_utc_offset"], rt_map=rt_map, snapshot=wm_snapshot,
            force_full=force_full,
        )
        info = watermark.summarize_plan(wm_plan)
        info["tracked"] = bool(wm_plan.get("track"))
        return wm_plan, info

    wm_payload = {
        "enabled": wm_cfg["enabled"],
        "config": wm_cfg,
        "state_file": str(wm_store.path),
        "state_exists": wm_store.path.exists(),
        "state_error": (wm_snapshot or {}).get("error"),
        "force_full": force_full,
    }
    if cfg.get("version") == 2:
        active_codes = [
            w["code"] for w in cfg["warehouses"]
            if w.get("enabled") and in_active_window(schedule_now, w["active_start"], w["active_end"])
        ]
        due_tasks = plan_due_tasks(cfg, schedule_now)
        wm_plans = {}
        for task in due_tasks:
            key = "%s|%s" % (task["warehouse_code"], task["query_code"])
            if key in wm_plans:
                continue
            _, info = _wm_info(task["warehouse_code"], task["query_code"], task["window_days"])
            wm_plans[key] = info
        wm_payload["due_plans_if_run_now"] = wm_plans
        payload = {
            "config_path": str(Path(args.config)),
            "config_source": plan["config_source"],
            "machine_now": _time_text(local_now),
            "schedule_now": _time_text(schedule_now),
            "schedule_utc_offset": cfg["schedule_utc_offset"],
            "enabled": cfg["enabled"],
            "version": 2,
            "warehouse": None,
            "warehouses": [w["code"] for w in cfg["warehouses"]],
            "active_warehouses_now": active_codes,
            "active_now": bool(active_codes),
            "phase_count": cfg["phase_count"],
            "workers": cfg["workers"],
            "cloud_base_url": cfg["cloud_base_url"],
            "due_tasks_if_run_now": [
                {k: t[k] for k in ("warehouse_code", "query_code", "kind", "phase",
                                   "release_after_seconds", "window_days")}
                for t in due_tasks
            ],
            "watermark": wm_payload,
        }
        if plan["config_source"] == "cloud":
            payload["config_revision"] = plan["revision"]
            payload["config_updated_at"] = plan["updated_at"]
            payload["config_updated_by"] = plan["updated_by"]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    active = in_active_window(schedule_now, cfg["active_start"], cfg["active_end"])
    effective = {}
    wm_plans = {}
    for code, days in cfg["rolling_days"].items():
        wm_plan, info = _wm_info(cfg["warehouse"], code, days)
        effective[code] = {
            "window_days": days,
            "window_start": wm_plan["window_start"],
            "window_end": wm_plan["window_end"],
        }
        wm_plans[code] = info
    wm_payload["plans_if_run_now"] = wm_plans
    payload = {
        "config_path": str(Path(args.config)),
        "config_source": plan["config_source"],
        "execution_mode": "legacy" if args.legacy else "node",
        "machine_now": _time_text(local_now),
        "schedule_now": _time_text(schedule_now),
        "schedule_utc_offset": cfg["schedule_utc_offset"],
        "enabled": cfg["enabled"],
        "warehouse": cfg["warehouse"],
        "active_window": {"start": cfg["active_start"], "end": cfg["active_end"]},
        "active_now": active,
        "rolling_days": cfg["rolling_days"],
        "workers": cfg["workers"],
        "cloud_base_url": cfg["cloud_base_url"],
        "effective_windows_if_run_now": effective,
        "watermark": wm_payload,
    }
    if plan["config_source"] == "cloud":
        payload["config_revision"] = plan["revision"]
        payload["config_updated_at"] = plan["updated_at"]
        payload["config_updated_by"] = plan["updated_by"]
        payload["warehouse_definition"] = {
            key: plan["warehouse"].get(key)
            for key in ("code", "name", "schema", "ds_id")
        }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_run(args):
    log = setup_logging(str(DEFAULT_LOG_FILE), args.verbose)
    try:
        state = run_scheduled(
            args.config, logger=log,
            cloud_factory=CloudClient if args.legacy else None,
            legacy=args.legacy,
            force_full=bool(getattr(args, "full_replay", False)),
        )
    except SchedulerError as exc:
        log_event(log, logging.ERROR, "scheduler.config_error", error=str(exc))
        print("调度配置错误：%s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        log_event(log, logging.ERROR, "scheduler.fatal", error="%s: %s" % (type(exc).__name__, exc))
        print("调度执行器异常：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2
    print(json.dumps({
        "generated_at": state.get("generated_at"),
        "status": state.get("status"),
        "config_source": state.get("config_source"),
        "config_revision": state.get("config_revision"),
        "config_updated_at": state.get("config_updated_at"),
        "warehouse": state.get("warehouse"),
        "enabled": state.get("enabled"),
        "error": state.get("error"),
        "datadrive_profile": state.get("datadrive_profile"),
        "active_window": state.get("active_window"),
        "queries": [
            {key: q.get(key) for key in ("query_code", "window_days", "window_start", "window_end", "status", "tasks", "ok", "failed", "error", "watermark")}
            for q in state.get("queries", [])
        ],
        "duration_ms": state.get("duration_ms"),
    }, ensure_ascii=False, indent=2))
    return 1 if state.get("status") in ("failed", "config_unavailable", "config_invalid") else 0


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        try:
            return _cmd_check(args)
        except SchedulerError as exc:
            print("调度配置错误：%s" % exc, file=sys.stderr)
            return 2
    if args.command == "run":
        return _cmd_run(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
