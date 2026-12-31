# -*- coding: utf-8 -*-
"""DM 同步增量水位（保守、可回退，仅本地状态，不依赖外部服务）。

设计要点
--------
1. 水位键为 ``warehouse_code|query_code``，进度单位是 **UTC epoch 秒**：每次成功落账
   的窗口截止时刻（该窗口的 ``window_end`` 按运行时区 ``schedule_utc_offset`` 解释）。
   窗口文本始终按运行时区格式化，绝不使用本机时区；读回状态时会用保存的 offset
   重新解释 ``window_end``，与 epoch 不一致即视为状态损坏并回退整窗。
2. 只有查询结果全部 ``status == "applied"``（含同 run_id 幂等重放 ``duplicate_apply``）
   后才推进水位；失败、未 committed、未 apply、未切换配置、状态损坏都不推进。
3. 下一次窗口 = ``[max(now - rolling_days, watermark - overlap), now)``，永远不超出
   现有滚动整窗；无法安全缩小时自动整窗（``mode=full``）。
4. 现行 ship_tracking / receipt_putaway 的 SQL 按**业务日期**（订单 ENTRYDT / 收货
   上架 date1/date3）过滤，而状态会在订单/收货发生后继续变化并回溯到滚动窗内老行。
   因此它们是 ``backtracks=True`` 查询：
   - 若 ``full_reconcile_minutes == 0``：强制 ``overlap`` 覆盖整个滚动窗（否则会漏更新），
     实际退化为每轮整窗，零减量但绝对安全；
   - 若 ``full_reconcile_minutes > 0``：允许用较小 overlap 做增量，但按周期整窗全量对账，
     回溯到 overlap 之外的老行最多延迟一个对账周期被修正。
   快照类查询（box_status / box_unshipped / unreceived_balance）不在适用边界内，
   始终整窗、不记录水位。
5. 状态文件默认与 ``scheduler_last.json`` 同目录（即 ``tools/dm_sync/logs/watermark_state.json``，
   随现有 logs 目录被 .gitignore 忽略）；写操作使用进程内 RLock + 跨进程文件锁 +
   同目录临时文件 fsync 后 ``os.replace`` 原子替换。文件损坏按“无状态”处理：
   本次整窗、成功后重写有效状态。

本模块可独立单测；调度器集成见 ``scheduler.py``。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import threading
from pathlib import Path

from . import config

STATE_VERSION = 1
STATE_FILE_NAME = "watermark_state.json"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_OFFSET_RE = re.compile(r"^([+-])([01]\d|2[0-3]):([0-5]\d)$")

# overlap 最大 7 天；对账周期最大 7 天（1440*7 分钟）。
MAX_OVERLAP_SECONDS = 7 * 86400
MAX_RECONCILE_MINUTES = 7 * 1440
DEFAULT_OVERLAP_SECONDS = 1800
DEFAULT_RECONCILE_MINUTES = 30

_WATERMARK_KEYS = {"enabled", "overlap_seconds", "full_reconcile_minutes", "full_replay", "queries"}

# 查询适用边界。只有明确列出的查询才可能使用水位；其余一律整窗。
#   watermarkable: 是否允许水位机制
#   backtracks:    过滤列是否业务日期、状态更新会回溯滚动窗内老行
QUERY_POLICIES = {
    "ship_tracking": {
        "watermarkable": True,
        "backtracks": True,
        "time_basis": "o.ENTRYDT（订单日期）",
        "note": "后续拣货/复核/出库/回传状态会变化并回溯滚动窗内老订单",
    },
    "receipt_putaway": {
        "watermarkable": True,
        "backtracks": True,
        "time_basis": "A.date1（收货）/ C.date3（上架）",
        "note": "收货/上架/回传状态会后到并回溯滚动窗内老记录",
    },
    "unreceived_balance": {"watermarkable": False, "backtracks": True, "note": "整仓快照，不参与水位"},
    "box_status": {"watermarkable": False, "backtracks": True, "note": "箱状态数据集，不参与水位"},
    "box_unshipped": {"watermarkable": False, "backtracks": True, "note": "无时间窗快照，不参与水位"},
}


class WatermarkConfigError(ValueError):
    """水位配置非法。"""


def default_config():
    """保守默认：关闭水位，现有云端配置不带 watermark 字段时行为完全不变。"""
    return {
        "enabled": False,
        "overlap_seconds": DEFAULT_OVERLAP_SECONDS,
        "full_reconcile_minutes": DEFAULT_RECONCILE_MINUTES,
        "full_replay": False,
        "queries": None,
    }


def _int_value(value, field, low, high):
    if isinstance(value, bool) or not isinstance(value, int):
        raise WatermarkConfigError("watermark.%s 必须是整数" % field)
    if value < low or value > high:
        raise WatermarkConfigError("watermark.%s 必须在 %d-%d 之间" % (field, low, high))
    return value


def clean_config(raw, known_queries=None):
    """校验并补全 watermark 配置块；缺省字段取默认值。"""
    if not isinstance(raw, dict):
        raise WatermarkConfigError("watermark 必须是 JSON 对象")
    unknown = sorted(set(raw) - _WATERMARK_KEYS)
    if unknown:
        raise WatermarkConfigError("watermark 含未知字段：%s" % ", ".join(unknown))
    base = default_config()
    out = dict(base)
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise WatermarkConfigError("watermark.enabled 必须是 true / false")
        out["enabled"] = raw["enabled"]
    if "overlap_seconds" in raw:
        out["overlap_seconds"] = _int_value(
            raw["overlap_seconds"], "overlap_seconds", 1, MAX_OVERLAP_SECONDS
        )
    if "full_reconcile_minutes" in raw:
        out["full_reconcile_minutes"] = _int_value(
            raw["full_reconcile_minutes"], "full_reconcile_minutes", 0, MAX_RECONCILE_MINUTES
        )
    if "full_replay" in raw:
        if not isinstance(raw["full_replay"], bool):
            raise WatermarkConfigError("watermark.full_replay 必须是 true / false")
        out["full_replay"] = raw["full_replay"]
    if "queries" in raw and raw["queries"] is not None:
        value = raw["queries"]
        if not isinstance(value, list) or not value:
            raise WatermarkConfigError("watermark.queries 必须是非空查询 code 数组或 null")
        seen = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise WatermarkConfigError("watermark.queries 含非法查询 code")
            code = item.strip()
            if known_queries is not None and code not in known_queries:
                raise WatermarkConfigError("watermark.queries 含未知查询 code：%s" % code)
            if code not in seen:
                seen.append(code)
        out["queries"] = sorted(seen)
    return out


def effective_config(raw=None, known_queries=None):
    """把 cfg 里的 watermark 块（可能缺省或已规范化）变成完整配置。"""
    if raw is None:
        return default_config()
    return clean_config(raw, known_queries=known_queries)


def query_digest(query_code, queries_dir=None):
    """查询定义摘要：manifest.json + query.sql 变化即视为配置口径变化，强制回退整窗。"""
    qdir = Path(queries_dir) if queries_dir is not None else Path(config.DEFAULT_QUERIES_DIR)
    qdir = qdir / query_code
    digest = hashlib.sha256()
    for name in ("manifest.json", "query.sql"):
        path = qdir / name
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def fingerprint(query_code, warehouse_code, schema, ds_id, window_days, schedule_utc_offset,
                queries_dir=None):
    """配置兼容性指纹：查询定义、仓 schema/ds_id、滚动天数、运行时区任一变化都会整窗回退。"""
    payload = {
        "state_schema": STATE_VERSION,
        "query_code": query_code,
        "warehouse_code": warehouse_code,
        "schema": schema,
        "ds_id": ds_id,
        "window_days": window_days,
        "schedule_utc_offset": schedule_utc_offset,
        "query_digest": query_digest(query_code, queries_dir=queries_dir),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def default_state_path(anchor_state_path=None):
    """水位状态文件默认与 scheduler_last.json 同目录（生产为 tools/dm_sync/logs/）。"""
    anchor = Path(anchor_state_path) if anchor_state_path else (
        config.DM_SYNC_DIR / "logs" / "scheduler_last.json"
    )
    return anchor.with_name(STATE_FILE_NAME)


def _offset_timezone(text):
    if not isinstance(text, str):
        raise ValueError("offset 必须是字符串")
    match = _OFFSET_RE.match(text)
    if not match:
        raise ValueError("offset 非法")
    sign = 1 if match.group(1) == "+" else -1
    minutes = int(match.group(2)) * 60 + int(match.group(3))
    return dt.timezone(dt.timedelta(minutes=sign * minutes))


def _parse_epoch(text, offset_text):
    tz = _offset_timezone(offset_text)
    stamp = dt.datetime.strptime(text, TIME_FORMAT).replace(tzinfo=tz)
    return int(stamp.timestamp())


def _iso_utc(epoch):
    return dt.datetime.fromtimestamp(int(epoch), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_epoch(epoch, schedule_tz):
    return dt.datetime.fromtimestamp(int(epoch), schedule_tz).strftime(TIME_FORMAT)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_entry(raw, key, warehouse_code, query_code):
    """校验单条水位记录的结构与自洽性；不合法返回 None（调用方回退整窗）。"""
    if not isinstance(raw, dict):
        return None
    if raw.get("warehouse_code") != warehouse_code or raw.get("query_code") != query_code:
        return None
    epoch = raw.get("watermark_epoch")
    if not _is_int(epoch) or epoch <= 0:
        return None
    offset = raw.get("schedule_utc_offset")
    end_text = raw.get("window_end")
    if not isinstance(end_text, str):
        return None
    try:
        if _parse_epoch(end_text, offset) != epoch:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    value = raw.get("fingerprint")
    if not isinstance(value, str) or not value:
        return None
    last_full = raw.get("last_full_epoch")
    if last_full is not None and (not _is_int(last_full) or last_full > epoch):
        return None
    # 最近一次窗口自洽性：start < end，且 end 与水位一致。
    last_start = raw.get("last_window_start")
    last_end = raw.get("last_window_end")
    if last_start is not None or last_end is not None:
        if not isinstance(last_start, str) or not isinstance(last_end, str):
            return None
        try:
            start_epoch = _parse_epoch(last_start, offset)
            end_epoch = _parse_epoch(last_end, offset)
        except (ValueError, TypeError, OverflowError):
            return None
        if start_epoch >= end_epoch or end_epoch != epoch:
            return None
    return {
        "key": key,
        "warehouse_code": warehouse_code,
        "query_code": query_code,
        "watermark_epoch": epoch,
        "window_end": end_text,
        "schedule_utc_offset": offset,
        "fingerprint": value,
        "last_full_epoch": last_full,
    }


_PATH_LOCKS = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _thread_lock(path):
    resolved = str(Path(path).resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[resolved] = lock
        return lock


class WatermarkStore:
    """水位状态文件：原子写、线程/进程并发安全、损坏容错。"""

    def __init__(self, path=None):
        self.path = Path(path) if path else default_state_path()
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def _locked(self):
        with _thread_lock(self.path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.lock_path, "a+b")
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        fh.seek(0)
                        if os.name == "nt":
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                fh.close()

    def _read_unlocked(self):
        snapshot = {"entries": {}, "error": None, "invalid_keys": []}
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return snapshot
        except (OSError, UnicodeError) as exc:
            snapshot["error"] = "无法读取水位状态：%s" % exc
            return snapshot
        try:
            data = json.loads(raw_text)
        except ValueError as exc:
            snapshot["error"] = "水位状态不是合法 JSON：%s" % exc
            return snapshot
        if not isinstance(data, dict):
            snapshot["error"] = "水位状态顶层必须是 JSON 对象"
            return snapshot
        if data.get("version") != STATE_VERSION or isinstance(data.get("version"), bool):
            snapshot["error"] = "水位状态版本不受支持：%r" % (data.get("version"),)
            return snapshot
        entries = data.get("entries")
        if not isinstance(entries, dict):
            snapshot["error"] = "水位状态 entries 必须是对象"
            return snapshot
        snapshot["entries"] = entries
        return snapshot

    def read_snapshot(self, create_lock=True):
        """读取状态快照；文件缺失/损坏不抛异常，由计划阶段回退整窗。"""
        if not create_lock and not self.lock_path.exists():
            return self._read_unlocked()
        with self._locked():
            return self._read_unlocked()

    def _atomic_write(self, payload):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(
            "%s.tmp-%d-%d" % (self.path.name, os.getpid(), threading.get_ident())
        )
        data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(data)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(str(tmp), str(self.path))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def record_success(self, plan, run_ids=None, applied_at=None):
        """仅在成功落账后调用：推进该 warehouse|query 的水位；不倒退、不覆盖损坏之外的其他键。"""
        if not plan or not plan.get("track"):
            return None
        key = plan["key"]
        with self._locked():
            snapshot = self._read_unlocked()
            entries = {} if snapshot["error"] else dict(snapshot["entries"])
            existing = _valid_entry(
                entries.get(key), key, plan["warehouse_code"], plan["query_code"]
            )
            end_epoch = plan["window_end_epoch"]
            if (
                existing is not None
                and existing["fingerprint"] == plan["fingerprint"]
                and existing["watermark_epoch"] > end_epoch
            ):
                # 另一进程已推进到更晚的成功窗口：不倒退。
                return existing
            if plan["mode"] == "full":
                last_full = end_epoch
            else:
                last_full = plan.get("last_full_epoch")
                if existing is not None and existing["last_full_epoch"] is not None:
                    if last_full is None or existing["last_full_epoch"] > last_full:
                        last_full = existing["last_full_epoch"]
            run_ids = [str(item) for item in (run_ids or []) if item]
            entry = {
                "warehouse_code": plan["warehouse_code"],
                "query_code": plan["query_code"],
                "watermark_epoch": end_epoch,
                "window_end": plan["window_end"],
                "schedule_utc_offset": plan["schedule_utc_offset"],
                "fingerprint": plan["fingerprint"],
                "last_full_epoch": last_full,
                "last_mode": plan["mode"],
                "last_reason": plan["reason"],
                "last_window_start": plan["window_start"],
                "last_window_end": plan["window_end"],
                "last_run_id": run_ids[0] if run_ids else None,
                "last_run_ids": run_ids,
                "last_applied_at": applied_at,
                "updated_at_utc": _iso_utc(end_epoch),
            }
            entries[key] = entry
            payload = {
                "version": STATE_VERSION,
                "updated_at_utc": _iso_utc(end_epoch),
                "entries": entries,
            }
            self._atomic_write(payload)
            return entry


def _plan_base(wm_cfg, warehouse_code, query_code, now_epoch, full_start_epoch, full_start_text,
               window_end_text, schedule_utc_offset, window_days, fingerprint_value):
    return {
        "key": "%s|%s" % (warehouse_code, query_code),
        "warehouse_code": warehouse_code,
        "query_code": query_code,
        "track": False,
        "mode": "full",
        "reason": "disabled",
        "window_days": window_days,
        "window_start": full_start_text,
        "window_end": window_end_text,
        "window_start_epoch": full_start_epoch,
        "window_end_epoch": now_epoch,
        "full_window_start": full_start_text,
        "full_window_start_epoch": full_start_epoch,
        "schedule_utc_offset": schedule_utc_offset,
        "overlap_seconds": wm_cfg.get("overlap_seconds"),
        "fingerprint": fingerprint_value,
        "watermark_before": None,
        "last_full_epoch": None,
        "config": wm_cfg,
    }


def plan_window(wm_cfg, warehouse_code, query_code, window_days, schedule_now, schedule_tz,
                schedule_utc_offset, fingerprint_fn=None, store=None, snapshot=None,
                force_full=False):
    """计算本次 (warehouse, query) 的取数窗口。

    schedule_now 是运行时区下的 naive datetime；水位 epoch 由 ``schedule_now`` 按
    ``schedule_tz``（即 schedule_utc_offset）解释得到，不使用本机时区。
    """
    now_epoch = int(schedule_now.replace(tzinfo=schedule_tz).timestamp())
    window_end_text = schedule_now.strftime(TIME_FORMAT)
    full_start_epoch = now_epoch - int(window_days) * 86400
    full_start_text = _format_epoch(full_start_epoch, schedule_tz)
    fp = fingerprint_fn() if callable(fingerprint_fn) else fingerprint_fn
    plan = _plan_base(
        wm_cfg, warehouse_code, query_code, now_epoch, full_start_epoch, full_start_text,
        window_end_text, schedule_utc_offset, window_days, fp,
    )
    if not wm_cfg.get("enabled"):
        plan["reason"] = "disabled"
        return plan
    policy = QUERY_POLICIES.get(query_code)
    if not policy or not policy.get("watermarkable"):
        plan["reason"] = "not_applicable"
        return plan
    allow = wm_cfg.get("queries")
    if allow is not None and query_code not in allow:
        plan["reason"] = "not_applicable"
        return plan
    plan["track"] = True
    if snapshot is None:
        if store is None:
            snapshot = {"entries": {}, "error": "状态存储不可用"}
        else:
            snapshot = store.read_snapshot()
    key = plan["key"]
    raw_entries = {} if snapshot.get("error") else (snapshot.get("entries") or {})
    raw_entry = raw_entries.get(key)
    entry = _valid_entry(raw_entry, key, warehouse_code, query_code) if raw_entry is not None else None
    if entry is not None:
        plan["watermark_before"] = entry["watermark_epoch"]
        plan["last_full_epoch"] = entry["last_full_epoch"]
    if force_full:
        # 手工全量重放：忽略水位，但仍记录当前水位用于审计。
        plan["reason"] = "full_replay"
        return plan
    if wm_cfg.get("full_replay"):
        plan["reason"] = "full_replay_config"
        return plan
    if snapshot.get("error"):
        plan["reason"] = "state_corrupt"
        return plan
    if entry is None:
        if raw_entry is not None:
            plan["reason"] = "state_invalid"
        else:
            plan["reason"] = "first_run"
        return plan
    if fp is None or entry["fingerprint"] != fp:
        plan["reason"] = "config_changed"
        return plan
    watermark_epoch = entry["watermark_epoch"]
    if watermark_epoch > now_epoch:
        plan["reason"] = "watermark_in_future"
        return plan
    if watermark_epoch <= full_start_epoch:
        plan["reason"] = "watermark_expired"
        return plan
    policy_backtracks = bool(policy.get("backtracks"))
    reconcile_minutes = int(wm_cfg.get("full_reconcile_minutes") or 0)
    overlap = int(wm_cfg.get("overlap_seconds") or 0)
    if policy_backtracks and reconcile_minutes <= 0:
        # 没有周期性全量对账时，回看必须覆盖整个滚动窗，否则老行更新会被漏掉。
        overlap = max(overlap, int(window_days) * 86400)
    start_epoch = max(full_start_epoch, watermark_epoch - overlap)
    plan["overlap_seconds"] = overlap
    if start_epoch <= full_start_epoch:
        plan["reason"] = "overlap_covers_full_window"
        return plan
    if reconcile_minutes > 0:
        last_full = entry["last_full_epoch"]
        if last_full is None or now_epoch - last_full >= reconcile_minutes * 60 or last_full > now_epoch:
            plan["reason"] = "scheduled_full_reconcile"
            return plan
    plan["mode"] = "incremental"
    plan["reason"] = "incremental"
    plan["window_start"] = _format_epoch(start_epoch, schedule_tz)
    plan["window_start_epoch"] = start_epoch
    return plan


def summarize_plan(plan):
    """输出到 scheduler_last.json / check 的紧凑信息（不含配置对象）。"""
    keys = (
        "mode", "reason", "window_start", "window_end", "overlap_seconds",
        "watermark_before", "last_full_epoch",
    )
    return {key: plan.get(key) for key in keys}
