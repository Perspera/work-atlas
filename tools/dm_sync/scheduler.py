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
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "tools.dm_sync"

from . import config, datadrive_profiles as dd, registry, runner  # noqa: E402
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
_ALLOWED_KEYS = _BUSINESS_KEYS | {"cloud_base_url"}
_CLOUD_BOOTSTRAP_KEYS = {"config_source", "cloud_base_url", "timeout"}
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
    return {
        "version": 1,
        "enabled": bool(raw["enabled"]),
        "warehouse": warehouse_code,
        "active_start": raw["active_start"],
        "active_end": raw["active_end"],
        "rolling_days": clean_days,
        "workers": workers,
        "schedule_utc_offset": raw["schedule_utc_offset"],
    }


def _validate_base_url(value, field="cloud_base_url"):
    if not isinstance(value, str) or not re.match(r"^https?://[^\s/]+", value):
        raise SchedulerError("%s 必须是 http(s):// 开头的地址" % field)
    return value.rstrip("/")


def validate_business_config(raw, query_limits=None, warehouses=None):
    """校验线上/执行共用的业务字段（不含 cloud_base_url）；不联网。"""
    if not isinstance(raw, dict):
        raise SchedulerError("调度配置必须是 JSON 对象")
    unknown = sorted(set(raw) - _BUSINESS_KEYS)
    if unknown:
        raise SchedulerError("调度配置含未知字段：%s" % ", ".join(unknown))
    missing = sorted(_BUSINESS_KEYS - set(raw))
    if missing:
        raise SchedulerError("调度配置缺少字段：%s" % ", ".join(missing))
    return _clean_business_values(raw, query_limits=query_limits, warehouses=warehouses)


def validate_config(raw, query_limits=None, warehouses=None):
    """校验本地文件模式配置（业务字段 + cloud_base_url）；不联网。"""
    if not isinstance(raw, dict):
        raise SchedulerError("调度配置必须是 JSON 对象")
    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        raise SchedulerError("调度配置含未知字段：%s" % ", ".join(unknown))
    missing = sorted(_ALLOWED_KEYS - set(raw))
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
    return {
        "config_source": "cloud",
        "cloud_base_url": _validate_base_url(raw["cloud_base_url"]),
        "timeout": float(timeout),
    }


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
        raw_wh = payload.get("warehouse")
        if not isinstance(raw_cfg, dict) or not isinstance(raw_wh, dict):
            raise ValueError("缺少 config 或 warehouse 对象")
        warehouse_map = {raw_wh.get("code"): raw_wh}
        cfg = validate_business_config(raw_cfg, warehouses=warehouse_map)
        runtime_wh = registry.validate_warehouses([raw_wh])[0]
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
    return {
        "config": cfg,
        "warehouse": runtime_wh,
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
            "revision": remote["revision"],
            "updated_at": remote["updated_at"],
            "updated_by": remote["updated_by"],
        }
    return {
        "config_source": "local",
        "config": startup,
        "warehouse": None,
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


def execute_scheduled(cfg, now=None, runner_fn=None, cloud_factory=None, logger=None,
                      lock_path=None, state_path=None, runtime_warehouse=None, provenance=None,
                      node_file=None, node_client=None, lease_heartbeat_seconds=None,
                      profile_resolver=None, legacy=False):
    """按已校验配置执行一次调度检查/运行，返回写入状态文件的摘要字典。"""
    now_dt = normalize_now(now)
    schedule_tz = _offset_timezone(cfg["schedule_utc_offset"])
    schedule_now = now_dt.astimezone(schedule_tz).replace(tzinfo=None)
    # 取数窗口、run_id/批次窗口与云端台账都使用运行时间段时区的本地时间，
    # 与手工演练（JST）保持一致；否则本机 CST 的窗口截止会早于已落账的 JST 截止。
    now_text = _time_text(schedule_now)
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
                    status = {
                        "disabled": "disabled",
                        "inactive": "disabled",
                        "config_changed": "config_changed",
                    }.get(reason, "standby")
                    state["status"] = status
                    state["lease"] = {
                        "granted": False,
                        "reason": reason,
                        "owner_node_id": lease_resp.get("owner_node_id"),
                        "config_revision": lease_resp.get("config_revision"),
                        "expires_at": lease_resp.get("expires_at"),
                        "node_id": node_id,
                    }
                    state["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
                    state["finished_at"] = _time_text(
                        schedule_now + dt.timedelta(milliseconds=state["duration_ms"])
                    )
                    if status == "config_changed":
                        state["error"] = "云端调度配置版本与本轮不一致，等待下一轮重取"
                    elif status == "disabled":
                        state["error"] = "云端调度未启用或本机已停用"
                    else:
                        state["error"] = "当前由其他节点执行或等待租约，本节点待命"
                    _write_state(state, state_path or DEFAULT_STATE_FILE)
                    log_event(
                        log, logging.INFO, "scheduler.lease_skipped", status=status, reason=reason,
                        owner_node_id=lease_resp.get("owner_node_id"), node_id=node_id,
                    )
                    return state
                token = lease_resp.get("lease_token")
                if not isinstance(token, str) or not token:
                    raise SchedulerError("申请执行租约失败：云端未返回 lease_token")
                cloud.lease_token = token
                lease_revision = lease_resp.get("config_revision", claim_payload["config_revision"])
                state["lease"] = {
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
                    owner_node_id=state["lease"]["owner_node_id"],
                    config_revision=lease_revision, expires_at=state["lease"].get("expires_at"),
                    renewed=state["lease"]["renewed"],
                )
            except Exception as exc:  # noqa: BLE001
                cloud_error = str(exc) if isinstance(exc, SchedulerError) else "%s: %s" % (type(exc).__name__, exc)
                log_event(log, logging.ERROR, "scheduler.lease_failed", error=cloud_error)
                state["lease"] = {"granted": False, "error": cloud_error}

        all_ok = cloud_error is None
        for code, days in cfg["rolling_days"].items():
            start_text = _time_text(schedule_now - dt.timedelta(days=days))
            end_text = now_text
            query_state = {
                "query_code": code, "window_days": days,
                "window_start": start_text, "window_end": end_text,
                "status": "failed", "tasks": 0, "ok": 0, "failed": 0,
                "results": [], "error": None,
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
                for task in query_state["results"]:
                    log_event(
                        log, logging.INFO if ok_here else logging.ERROR, "scheduler.query_done",
                        query=code, warehouse=cfg["warehouse"], status=task.get("status"),
                        run_id=task.get("run_id"), rows=task.get("expected_rows"),
                        duration_ms=task.get("duration_ms"), error=task.get("error"),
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
            renewer.stop()
            state["lease"]["renewed_count"] = renewer.renewed_count
            state["lease"]["last_error"] = renewer.last_error()
            if callable(getattr(cloud, "report_node_result", None)):
                report_error = state.get("error")
                if not report_error and state["status"] != "ok":
                    for query in state["queries"]:
                        if query.get("error"):
                            report_error = query["error"]
                            break
                    if not report_error:
                        report_error = "部分查询失败"
                try:
                    cloud.report_node_result(state["status"], error=report_error)
                except Exception as exc:  # noqa: BLE001
                    log_event(log, logging.WARNING, "scheduler.node_report_failed",
                              error="%s: %s" % (type(exc).__name__, exc))
            try:
                released = cloud.release_lease(renewer.token)
                state["lease"]["released"] = bool(isinstance(released, dict) and released.get("released"))
            except Exception as exc:  # noqa: BLE001
                state["lease"]["released"] = False
                state["lease"]["release_error"] = "%s: %s" % (type(exc).__name__, exc)
                log_event(log, logging.WARNING, "scheduler.lease_release_failed",
                          error=state["lease"]["release_error"])
            renewer.released = True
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
                  lease_heartbeat_seconds=None, profile_resolver=None, legacy=False):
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
            profile_resolver=profile_resolver, legacy=legacy,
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
                "revision": remote["revision"],
                "updated_at": remote["updated_at"],
                "updated_by": remote["updated_by"],
            }
        else:
            plan = {
                "config_source": "local",
                "config": startup,
                "warehouse": None,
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
        node_file=node_file_path, node_client=node_client,
        lease_heartbeat_seconds=lease_heartbeat_seconds,
        profile_resolver=profile_resolver,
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

    p_run = sub.add_parser("run", help="在运行时间段内按 rolling_days 逐查询同步并增量落账")
    p_run.add_argument("--config", default=str(DEFAULT_CONFIG_FILE), help="调度配置路径")
    p_run.add_argument("--verbose", action="store_true", help="输出 DEBUG 级日志")
    p_run.add_argument("--legacy", action="store_true", help="旧后端单机兼容模式（不注册执行节点/不申请租约）")
    return parser


def _cmd_check(args):
    plan = resolve_execution_plan(
        args.config, cloud_factory=CloudClient if args.legacy else None,
    )
    cfg = plan["config"]
    now = normalize_now()
    local_now = now.astimezone().replace(tzinfo=None)
    schedule_tz = _offset_timezone(cfg["schedule_utc_offset"])
    schedule_now = now.astimezone(schedule_tz).replace(tzinfo=None)
    active = in_active_window(schedule_now, cfg["active_start"], cfg["active_end"])
    effective = {}
    for code, days in cfg["rolling_days"].items():
        effective[code] = {
            "window_days": days,
            "window_start": _time_text(schedule_now - dt.timedelta(days=days)),
            "window_end": _time_text(schedule_now),
        }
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
            {key: q.get(key) for key in ("query_code", "window_days", "window_start", "window_end", "status", "tasks", "ok", "failed", "error")}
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
