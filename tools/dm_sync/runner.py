# -*- coding: utf-8 -*-
"""DM 同步机器人核心流程：取数→规范化→分批上传→提交台账（M1）。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from . import config
from .cloud_client import CloudClient
from .datadrive_profiles import ProfileError, resolve_datadrive_profile
from .logging_util import get_logger, log_event
from .mcp_client import StreamableHttpMcpClient
from .normalize import normalize_rows
from .registry import (
    RegistryError,
    discover_queries,
    load_warehouses,
    render_sql,
    validate_warehouses,
    validate_window_text,
)
from .resilience import (
    CircuitBreaker,
    RetryPolicy,
    call_with_retry,
)


class RunnerError(Exception):
    """运行参数/配置/批次状态问题。"""


_PROFILE_UNSET = object()


def now_str():
    return dt.datetime.now().replace(microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def rows_sha256(rows):
    """与 backend/dm_sync/ledger.py rows_digest 完全一致的整批规范哈希。"""
    return hashlib.sha256(canonical_json(rows).encode("utf-8")).hexdigest()


def compute_run_id(query_code, warehouse_code, schema_name, window_start, window_end, digest, salt=""):
    seed = canonical_json({
        "query_code": query_code,
        "warehouse_code": warehouse_code,
        "schema_name": schema_name,
        "window_start": window_start,
        "window_end": window_end,
        "rows_sha256": digest,
        "salt": salt or "",
    })
    return "dm-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _parse_window(value, where):
    validate_window_text(value, where)
    return dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


def _format_window(value):
    return value.strftime("%Y-%m-%d %H:%M:%S")


def window_days_for(manifest, warehouse=None):
    """返回查询在当前仓库下的默认取数天数。

    优先取 ``warehouse["default_window_days"][manifest["code"]]``；仓库未配置该字段、
    或该字段未覆盖此查询时，回退 ``manifest["window_days"]``。结果必须为正整数且不超过
    ``manifest["max_window_days"]``，否则抛 RunnerError。
    """
    days = manifest["window_days"]
    source = "manifest.window_days"
    query_code = manifest.get("code")
    if isinstance(warehouse, dict):
        policy = warehouse.get("default_window_days")
        if policy is not None:
            wh_code = warehouse.get("code")
            if not isinstance(policy, dict) or not policy:
                raise RunnerError("仓库 %s 的 default_window_days 必须是非空对象" % wh_code)
            if query_code in policy:
                days = policy[query_code]
                source = "仓库 %s 的 default_window_days[%s]" % (wh_code, query_code)
                if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
                    raise RunnerError("%s 必须是正整数" % source)
    max_days = manifest["max_window_days"]
    if days > max_days:
        raise RunnerError("查询 %s 的默认窗口 %d 天超过 max_window_days=%d 天（来源：%s）"
                          % (query_code, days, max_days, source))
    return days


def resolve_window(manifest, window_start=None, window_end=None, now=None, warehouse=None):
    """返回半开窗口 [start, end) 文本。

    未显式给出 window_start 时，start = end - 默认天数；默认天数按
    ``window_days_for(manifest, warehouse)`` 解析（仓库/查询策略优先，其次 manifest.window_days）。
    显式 window_start/window_end 优先；未给 window_end 时 end = now。窗口长度始终受
    manifest.max_window_days 约束。不传 warehouse 时行为与旧版一致。
    """
    if now is None:
        now = dt.datetime.now().replace(microsecond=0)
    elif isinstance(now, str):
        now = _parse_window(now, "now")
    end = _parse_window(window_end, "window_end") if window_end is not None else now
    if window_start is not None:
        start = _parse_window(window_start, "window_start")
    else:
        start = end - dt.timedelta(days=window_days_for(manifest, warehouse))
    if start >= end:
        raise RunnerError("window_start 必须早于 window_end")
    if end - start > dt.timedelta(days=manifest["max_window_days"]):
        raise RunnerError("窗口长度超过查询 %s 的 max_window_days=%d 天"
                          % (manifest["code"], manifest["max_window_days"]))
    return _format_window(start), _format_window(end)


def select_queries(queries, codes=None):
    if not codes:
        return list(queries)
    by_code = {q["manifest"]["code"]: q for q in queries}
    unknown = [c for c in codes if c not in by_code]
    if unknown:
        raise RunnerError("未知查询 code：%s（可选：%s）" % (", ".join(unknown), ", ".join(sorted(by_code))))
    out = []
    seen = set()
    for code in codes:
        if code not in seen:
            out.append(by_code[code])
            seen.add(code)
    return out


def select_warehouses(warehouses, codes=None):
    if not codes:
        return list(warehouses)
    by_code = {w["code"]: w for w in warehouses}
    unknown = [c for c in codes if c not in by_code]
    if unknown:
        raise RunnerError("未知仓库 code：%s（可选：%s）" % (", ".join(unknown), ", ".join(sorted(by_code))))
    out = []
    seen = set()
    for code in codes:
        if code not in seen:
            out.append(by_code[code])
            seen.add(code)
    return out


def duplicate_stats(rows, key_fields):
    counts = {}
    for row in rows:
        key = canonical_json([row.get(name) for name in key_fields])
        counts[key] = counts.get(key, 0) + 1
    return {
        "key_fields": list(key_fields),
        "distinct_keys": len(counts),
        "duplicate_key_groups": sum(1 for n in counts.values() if n > 1),
        "duplicate_excess_rows": sum(n - 1 for n in counts.values() if n > 1),
        "max_group_size": max(counts.values()) if counts else 0,
    }


def _short_error(exc, limit=1000):
    text = "%s: %s" % (type(exc).__name__, exc)
    return text if len(text) <= limit else text[:limit] + "…"


def _default_client_factory(timeout, datadrive_profile=None):
    if datadrive_profile is None:
        return StreamableHttpMcpClient(timeout=timeout)
    return StreamableHttpMcpClient(
        url=datadrive_profile.mcp_url,
        token=datadrive_profile.token,
        timeout=timeout,
    )


def _format_window(value):
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _window_slices(start, end, max_seconds):
    """按固定秒数切分 [start, end)，最后一片不超过 end。"""
    delta = dt.timedelta(seconds=max_seconds)
    cursor = start
    while cursor < end:
        nxt = min(cursor + delta, end)
        yield cursor, nxt
        cursor = nxt


def _fetch_page(client, query, warehouse, manifest, start, end):
    """一次 DataDrive 查询，绝不要求超过服务端单次上限。"""
    sql = render_sql(manifest, query["sql_template"], warehouse,
                     _format_window(start), _format_window(end))
    page_rows = config.DATADRIVE_PAGE_SIZE
    raw = client.query_direct(
        sql, manifest["ds_id"], page_rows,
        timeout=manifest["timeout_seconds"],
    )
    if not isinstance(raw, list):
        raise RunnerError("DataDrive 返回的行集不是列表")
    if len(raw) > page_rows:
        raise RunnerError("DataDrive 返回 %s 行，超过单次安全上限 %s" % (len(raw), page_rows))
    return raw


def _fetch_chunk(client, query, warehouse, manifest, start, end):
    """取一个可安全内点的片段；满页视为可能截断并继续二分。

    每个叶子只执行一次 query_direct；不会用 OFFSET 在两次查询之间拼页。
    这样即使业务状态在抓取期间变化，同一叶子内的行仍来自一次快照。
    """
    raw = _fetch_page(client, query, warehouse, manifest, start, end)
    if len(raw) < config.DATADRIVE_PAGE_SIZE:
        return raw, False
    span_seconds = int((end - start).total_seconds())
    if span_seconds <= 1:
        raise RunnerError(
            "DM 查询在单一秒时间片 %s 内返回满页 %s 行，无法安全确认是否截断"
            % (_format_window(start), config.DATADRIVE_PAGE_SIZE)
        )
    mid = start + dt.timedelta(seconds=span_seconds // 2)
    if not (start < mid < end):
        raise RunnerError("DM 分片窗口无法继续二分：%s ~ %s"
                          % (_format_window(start), _format_window(end)))
    first, _ = _fetch_chunk(client, query, warehouse, manifest, start, mid)
    second, _ = _fetch_chunk(client, query, warehouse, manifest, mid, end)
    return first + second, True


def _fetch_stable_raw(client, query, warehouse, manifest, window_start, window_end):
    """不依赖 OFFSET 的完整取数。

    超过一天的长窗口先试一次整窗单查询；不足一页直接采用（兼容小窗口、
    空窗口和所有既有 dry-run 假客户端）。满页无法判断是否截断，改为按
    STABLE_FETCH_SLICE_SECONDS 分片；任一片满页则继续二分。
    """
    start = _parse_window(window_start, "window_start")
    end = _parse_window(window_end, "window_end")
    slice_seconds = max(1, int(config.STABLE_FETCH_SLICE_SECONDS))
    if int((end - start).total_seconds()) > slice_seconds:
        raw = _fetch_page(client, query, warehouse, manifest, start, end)
        if len(raw) < config.DATADRIVE_PAGE_SIZE:
            return raw, False
        rows = []
        for part_start, part_end in _window_slices(start, end, slice_seconds):
            part, _ = _fetch_chunk(client, query, warehouse, manifest, part_start, part_end)
            rows.extend(part)
        return rows, True
    return _fetch_chunk(client, query, warehouse, manifest, start, end)


def _fetch_snapshot_raw(client, query, warehouse, manifest, window_start, window_end):
    """snapshot_only：单次逻辑查询取整仓当前状态，再在客户端内按固定排序分页。

    query_direct 在 max_rows > 5000 时会用 ORDER BY + OFFSET/FETCH 顺序翻页；
    SQL 自带稳定排序，避免把“当前状态”查询当时间序列切片重复抓取。
    """
    sql = render_sql(manifest, query["sql_template"], warehouse, window_start, window_end)
    raw = client.query_direct(sql, manifest["ds_id"], manifest["max_rows"],
                              timeout=manifest["timeout_seconds"])
    if not isinstance(raw, list):
        raise RunnerError("DataDrive 返回的行集不是列表")
    if len(raw) > manifest["max_rows"]:
        raise RunnerError("DataDrive 返回 %s 行，超过 manifest.max_rows=%s"
                          % (len(raw), manifest["max_rows"]))
    return raw, False


def _merge_slice_rows(rows, key_fields, mode):
    """合并分片产生的跨片重复键；默认拒绝，只有显式声明 last 才后读覆盖。"""
    if mode != "last":
        return rows, 0
    merged = {}
    removed = 0
    for row in rows:
        key = canonical_json([row.get(name) for name in key_fields])
        if key in merged:
            removed += 1
        merged[key] = row
    return list(merged.values()), removed


def fetch_rows(query, warehouse, window_start, window_end, client_factory=None,
               retry_policy=None, breaker=None, reject_duplicate_keys=True):
    """渲染 SQL、稳定分片取数、规范化；网络错误按策略重试。

    ``reject_duplicate_keys=False`` 仅供 dry-run 展示重复统计；实际提交前
    仍必须保证业务键唯一，否则在创建/提交云端批次前直接拒绝。
    """
    manifest = query["manifest"]
    factory = client_factory or _default_client_factory

    def attempt():
        client = factory(manifest["timeout_seconds"])
        client.initialize()
        if manifest["mode"] == "snapshot_only":
            raw_rows, sliced = _fetch_snapshot_raw(
                client, query, warehouse, manifest, window_start, window_end,
            )
        else:
            raw_rows, sliced = _fetch_stable_raw(
                client, query, warehouse, manifest, window_start, window_end,
            )
        rows = normalize_rows(raw_rows, manifest)
        # snapshot_only 也可能返回同键多行：箱号被重复装载、或源端重复行。
        # 只有 manifest 显式声明 last 时才按 SQL 排序保留最后一行，否则仍拒绝。
        rows, merged = _merge_slice_rows(
            rows, manifest["key_fields"],
            manifest.get("slice_dedupe", "reject")
            if (sliced or manifest["mode"] == "snapshot_only") else "reject",
        )
        stats = duplicate_stats(rows, manifest["key_fields"])
        if reject_duplicate_keys and stats["duplicate_key_groups"]:
            raise RunnerError(
                "DM 查询 %s 返回重复业务键：%s 组 / 多 %s 行；拒绝上传或落账"
                % (manifest["code"], stats["duplicate_key_groups"],
                   stats["duplicate_excess_rows"])
            )
        return rows

    return call_with_retry(attempt, retry_policy, breaker)


def _best_effort_failure(cloud, cloud_policy, cloud_breaker, query_code, warehouse_code,
                         run_id, message, logger):
    """尽最大努力把失败批次写入台账；不掩盖原始异常。"""
    if cloud is None:
        return False
    payload = {
        "query_code": query_code,
        "warehouse_code": warehouse_code,
        "error": (message or "unknown error")[:1000],
    }
    if run_id:
        payload["run_id"] = run_id
    try:
        call_with_retry(lambda: cloud.report_failure(payload), cloud_policy, cloud_breaker)
        log_event(logger, logging.INFO, "task.failure_recorded", query=query_code,
                  warehouse=warehouse_code, run_id=run_id)
        return True
    except Exception as exc:  # noqa: BLE001
        log_event(logger, logging.WARNING, "task.failure_report_failed", query=query_code,
                  warehouse=warehouse_code, run_id=run_id, error=_short_error(exc))
        return False


def run_task(query, warehouse, window_start, window_end, chunk_size, run_id_salt,
             dry_run, cloud, dm_client_factory, dm_policy, dm_breaker,
             cloud_policy, cloud_breaker, logger, apply=False, schedule_utc_offset=None):
    manifest = query["manifest"]
    query_code = manifest["code"]
    wh_code = warehouse["code"]
    started = time.monotonic()
    base = {
        "query_code": query_code,
        "query_name": manifest.get("name", query_code),
        "warehouse_code": wh_code,
        "warehouse_name": warehouse.get("name", ""),
        "window_start": window_start,
        "window_end": window_end,
    }
    if schedule_utc_offset is not None:
        base["schedule_utc_offset"] = schedule_utc_offset
    log_event(logger, logging.INFO, "task.start", query=query_code, warehouse=wh_code,
              window_start=window_start, window_end=window_end, dry_run=str(dry_run))

    try:
        rows = fetch_rows(
            query, warehouse, window_start, window_end,
            client_factory=dm_client_factory, retry_policy=dm_policy, breaker=dm_breaker,
            reject_duplicate_keys=not dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        message = "DM 取数/规范化失败：" + _short_error(exc)
        if not dry_run:
            _best_effort_failure(cloud, cloud_policy, cloud_breaker, query_code, wh_code,
                                 None, message, logger)
        result = dict(base, status="failed", error=message,
                      duration_ms=int((time.monotonic() - started) * 1000))
        log_event(logger, logging.ERROR, "task.failed", query=query_code, warehouse=wh_code,
                  error=message, duration_ms=result["duration_ms"])
        return result

    digest = rows_sha256(rows)
    total_chunks = (len(rows) + chunk_size - 1) // chunk_size if rows else 0
    if dry_run:
        stats = duplicate_stats(rows, manifest["key_fields"])
        result = dict(
            base, status="dry-run-ok", expected_rows=len(rows), total_chunks=total_chunks,
            rows_sha256=digest, duplicate=stats,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        log_event(logger, logging.INFO, "task.dry_run_ok", query=query_code, warehouse=wh_code,
                  rows=len(rows), chunks=total_chunks, duplicate_groups=stats["duplicate_key_groups"],
                  duplicate_excess_rows=stats["duplicate_excess_rows"])
        return result

    run_id = compute_run_id(
        query_code, wh_code, warehouse["schema"], window_start, window_end, digest, run_id_salt
    )
    base["run_id"] = run_id
    base["expected_rows"] = len(rows)
    base["total_chunks"] = total_chunks
    base["rows_sha256"] = digest
    create_payload = {
        "run_id": run_id,
        "query_code": query_code,
        "warehouse_code": wh_code,
        "schema_name": warehouse["schema"],
        "ds_id": manifest["ds_id"],
        "mode": manifest["mode"],
        "target_table": manifest.get("target_table") or None,
        "window_start": window_start,
        "window_end": window_end,
        "expected_rows": len(rows),
        "total_chunks": total_chunks,
        "rows_sha256": digest,
        "columns": manifest["columns"],
        "key_fields": manifest["key_fields"],
        "catalog": manifest,
    }
    if schedule_utc_offset is not None:
        create_payload["schedule_utc_offset"] = schedule_utc_offset

    try:
        created = call_with_retry(
            lambda: cloud.create_batch(create_payload), cloud_policy, cloud_breaker
        )
    except Exception as exc:  # noqa: BLE001
        message = "云端创建批次失败：" + _short_error(exc)
        _best_effort_failure(cloud, cloud_policy, cloud_breaker, query_code, wh_code,
                             run_id, message, logger)
        result = dict(base, status="failed", error=message,
                      duration_ms=int((time.monotonic() - started) * 1000))
        log_event(logger, logging.ERROR, "task.failed", query=query_code, warehouse=wh_code,
                  run_id=run_id, error=message)
        return result

    status = created.get("status")
    if status == "committed":
        result = dict(
            base, status="committed", duplicate_batch=True,
            stored_rows=created.get("stored_rows", len(rows)),
            committed_at=created.get("committed_at"),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        log_event(logger, logging.INFO, "task.committed_duplicate", query=query_code,
                  warehouse=wh_code, run_id=run_id, rows=result["stored_rows"])
        if not apply:
            return result
        return _apply_committed(cloud, run_id, result, cloud_policy, cloud_breaker, logger, started)

    if status == "failed":
        message = "同 run_id 的批次已失败：%s；请复核后用 --run-id-salt 重新生成 run_id" % (
            created.get("error") or ""
        )
        result = dict(base, status="failed", error=message,
                      duration_ms=int((time.monotonic() - started) * 1000))
        log_event(logger, logging.ERROR, "task.failed", query=query_code, warehouse=wh_code,
                  run_id=run_id, error=message)
        return result

    # staging（首次创建或同 run_id 重试恢复）：逐片上传；服务端按分片哈希幂等。
    finalize_attempted = False
    try:
        for index in range(total_chunks):
            row_start = index * chunk_size
            chunk_payload = {
                "chunk_index": index,
                "row_start": row_start,
                "rows": rows[row_start:row_start + chunk_size],
            }
            call_with_retry(
                lambda payload=chunk_payload: cloud.add_chunk(run_id, payload),
                cloud_policy, cloud_breaker,
            )
        finalize_attempted = True
        finalized = call_with_retry(
            lambda: cloud.finalize(run_id, {
                "row_count": len(rows),
                "total_chunks": total_chunks,
                "rows_sha256": digest,
            }),
            cloud_policy, cloud_breaker,
        )
    except Exception as exc:  # noqa: BLE001
        # finalize 超时/断连时服务端可能已经提交成功（只是响应没回来）。
        # 落账端点只接受 committed 批次：探测性 apply 成功即证明已提交，
        # 避免把已提交批次误记为失败并遗留 committed 批次无人落账。
        if finalize_attempted and apply:
            recovered = _recover_after_finalize_error(
                cloud, run_id,
                dict(base, status="committed", stored_rows=len(rows)),
                logger, started,
            )
            if recovered is not None:
                return recovered
        message = "云端分片写入/提交失败：" + _short_error(exc)
        _best_effort_failure(cloud, cloud_policy, cloud_breaker, query_code, wh_code,
                             run_id, message, logger)
        result = dict(base, status="failed", error=message,
                      duration_ms=int((time.monotonic() - started) * 1000))
        log_event(logger, logging.ERROR, "task.failed", query=query_code, warehouse=wh_code,
                  run_id=run_id, error=message)
        return result

    result = dict(
        base, status=finalized.get("status", "committed"),
        stored_rows=finalized.get("stored_rows", len(rows)),
        committed_at=finalized.get("committed_at"),
        duplicate_finalize=bool(finalized.get("duplicate")),
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    log_event(logger, logging.INFO, "task.committed", query=query_code, warehouse=wh_code,
              run_id=run_id, rows=result.get("stored_rows"), chunks=total_chunks)
    if apply:
        return _apply_committed(cloud, run_id, result, cloud_policy, cloud_breaker, logger, started)
    return result


def _recover_after_finalize_error(cloud, run_id, context, logger, started):
    """finalize 客户端拿到异常后，探测性地直接 apply 该批次。

    只在云端确认批次已 committed 并成功落账（status=applied）时返回结果；
    未提交、已被别处落账之外的其他失败一律返回 None，由调用方保留原始
    finalize 失败结果。这里不捕获 KeyboardInterrupt/SystemExit。
    """
    query_code = context.get("query_code")
    wh_code = context.get("warehouse_code")
    try:
        applied = cloud.apply_batch(run_id)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(applied, dict) or applied.get("status") != "applied":
        return None
    counts = applied.get("counts") or {}
    result = dict(
        context, status="applied",
        duplicate_apply=bool(applied.get("duplicate")),
        applied_at=applied.get("applied_at"),
        applied_by=applied.get("applied_by"),
        apply_counts=counts,
        ledger_apply=applied,
        finalize_recovered=True,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    log_event(logger, logging.WARNING, "task.applied_recovered",
              query=query_code, warehouse=wh_code, run_id=run_id,
              duplicate=result["duplicate_apply"],
              inserted=counts.get("inserted"), updated=counts.get("updated"))
    return result


def _apply_committed(cloud, run_id, context, cloud_policy, cloud_breaker, logger, started):
    """提交成功后调用云端增量落账；失败不回滚已提交的 dm_* 暂存批次。"""
    query_code = context.get("query_code")
    wh_code = context.get("warehouse_code")
    try:
        applied = call_with_retry(
            lambda: cloud.apply_batch(run_id), cloud_policy, cloud_breaker
        )
    except Exception as exc:  # noqa: BLE001
        message = "云端增量落账失败：" + _short_error(exc)
        result = dict(
            context, status="failed", error=message,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        log_event(logger, logging.ERROR, "task.apply_failed", query=query_code,
                  warehouse=wh_code, run_id=run_id, error=message)
        return result
    if not isinstance(applied, dict) or applied.get("status") != "applied":
        message = "云端增量落账返回异常结果：%s" % _short_error(
            "status=%r" % (applied.get("status") if isinstance(applied, dict) else type(applied).__name__)
        )
        result = dict(
            context, status="failed", error=message,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        log_event(logger, logging.ERROR, "task.apply_failed", query=query_code,
                  warehouse=wh_code, run_id=run_id, error=message)
        return result
    result = dict(
        context, status="applied",
        duplicate_apply=bool(applied.get("duplicate")),
        applied_at=applied.get("applied_at"),
        applied_by=applied.get("applied_by"),
        apply_counts=applied.get("counts") or {},
        ledger_apply=applied,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    counts = result["apply_counts"]
    log_event(logger, logging.INFO, "task.applied", query=query_code, warehouse=wh_code,
              run_id=run_id, duplicate=result["duplicate_apply"],
              inserted=counts.get("inserted"), taken_over=counts.get("taken_over"),
              updated=counts.get("updated"), frozen_legacy=counts.get("frozen_legacy"),
              frozen_dm=counts.get("frozen_dm"))
    return result


def run_sync(queries_dir=None, warehouses_file=None, query_codes=None, warehouse_codes=None,
             window_start=None, window_end=None, chunk_size=None, dry_run=False,
             run_id_salt="", cloud=None, dm_client_factory=None, dm_policy=None,
             cloud_policy=None, dm_breaker=None, cloud_breaker=None, logger=None, now=None,
             workers=None, apply=False, warehouse_definitions=None, schedule_utc_offset=None,
             datadrive_profile=_PROFILE_UNSET):
    """执行一组查询×仓库；返回可直接 JSON 化的结果字典。"""
    if chunk_size is None:
        chunk_size = config.DEFAULT_CHUNK_SIZE
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or not (1 <= chunk_size <= config.MAX_CHUNK_ROWS):
        raise RunnerError("chunk_size 必须是 1-%d 的整数" % config.MAX_CHUNK_ROWS)
    if workers is None:
        workers = config.DEFAULT_WORKERS
    if not isinstance(workers, int) or isinstance(workers, bool) or not (1 <= workers <= config.MAX_WORKERS):
        raise RunnerError("workers 必须是 1-%d 的整数" % config.MAX_WORKERS)
    if dry_run and apply:
        raise RunnerError("dry-run 不能同时使用 --apply；请先 dry-run 核对，再单独 run --apply")
    if not isinstance(run_id_salt, str) or len(run_id_salt) > 64:
        raise RunnerError("run_id_salt 必须是不超过 64 字符的字符串")
    if datadrive_profile is _PROFILE_UNSET:
        try:
            datadrive_profile = resolve_datadrive_profile()
        except ProfileError as exc:
            raise RunnerError(str(exc)) from None
    try:
        all_queries = discover_queries(queries_dir)
        if warehouse_definitions is None:
            all_warehouses = load_warehouses(warehouses_file)
        else:
            all_warehouses = validate_warehouses(warehouse_definitions)
        queries = select_queries(all_queries, query_codes)
        if query_codes is None:
            # 手工 run_sync 默认只跑时间窗增量查询（发运/收货）；整仓快照
            # 由调度器的 SNAPSHOT_TASKS 到点触发，或在显式指定 query_codes 时执行。
            queries = [q for q in queries if q["manifest"].get("mode") != "snapshot_only"]
        warehouses = select_warehouses(all_warehouses, warehouse_codes)
    except RegistryError as exc:
        raise RunnerError(str(exc)) from None

    if isinstance(now, dt.datetime):
        now_dt = now
    elif isinstance(now, str):
        now_dt = _parse_window(now, "now")
    else:
        now_dt = dt.datetime.now().replace(microsecond=0)
    tasks = []
    for query in queries:
        manifest = query["manifest"]
        for warehouse in warehouses:
            if warehouse.get("ds_id") != manifest["ds_id"]:
                raise RunnerError("仓库 %s 的 ds_id 与查询 %s 不一致" % (warehouse["code"], manifest["code"]))
            # 窗口按 (query, warehouse) 各自解析：默认天数取该仓库的 default_window_days。
            wstart, wend = resolve_window(manifest, window_start, window_end, now_dt,
                                          warehouse=warehouse)
            tasks.append((query, warehouse, wstart, wend))

    logger = logger or get_logger()
    dm_policy = dm_policy or RetryPolicy(
        attempts=config.DEFAULT_RETRY_ATTEMPTS,
        base_delay=config.DEFAULT_RETRY_DELAY,
        max_delay=config.DEFAULT_MAX_DELAY,
    )
    cloud_policy = cloud_policy or RetryPolicy(
        attempts=config.DEFAULT_RETRY_ATTEMPTS,
        base_delay=config.DEFAULT_RETRY_DELAY,
        max_delay=config.DEFAULT_MAX_DELAY,
    )
    dm_breaker = dm_breaker or CircuitBreaker(
        threshold=config.DEFAULT_CIRCUIT_THRESHOLD,
        cooldown_seconds=config.DEFAULT_CIRCUIT_COOLDOWN,
    )
    cloud_breaker = cloud_breaker or CircuitBreaker(
        threshold=config.DEFAULT_CIRCUIT_THRESHOLD,
        cooldown_seconds=config.DEFAULT_CIRCUIT_COOLDOWN,
    )
    if not dry_run and cloud is None:
        cloud = CloudClient()
    if dm_client_factory is None:
        if datadrive_profile is not None:
            def dm_client_factory(timeout, _profile=datadrive_profile):
                return _default_client_factory(timeout, _profile)
        else:
            dm_client_factory = _default_client_factory

    def _run_one(task):
        query, warehouse, wstart, wend = task
        return run_task(
            query, warehouse, wstart, wend, chunk_size, run_id_salt, dry_run,
            cloud, dm_client_factory, dm_policy, dm_breaker,
            cloud_policy, cloud_breaker, logger, apply=bool(apply),
            schedule_utc_offset=schedule_utc_offset,
        )

    if workers == 1 or len(tasks) <= 1:
        results = [_run_one(task) for task in tasks]
    else:
        # workers 是任务级并发上限；结果按 tasks 原顺序收集，日志可能交错。
        with ThreadPoolExecutor(max_workers=min(workers, len(tasks)),
                                thread_name_prefix="dm-sync") as pool:
            results = list(pool.map(_run_one, tasks))

    failed = sum(1 for r in results if r.get("status") == "failed")
    return {
        "generated_at": now_str(),
        "mode": "dry-run" if dry_run else "run",
        "datadrive_profile": (
            datadrive_profile.observable()
            if datadrive_profile is not None
            else {"id": None, "mode": "legacy"}
        ),
        "summary": {
            "tasks": len(results),
            "ok": len(results) - failed,
            "failed": failed,
        },
        "tasks": results,
    }


def format_result(result):
    return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False)
