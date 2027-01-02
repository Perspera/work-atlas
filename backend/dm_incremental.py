# -*- coding: utf-8 -*-
"""DM 增量落账：把云端已提交的 DM 批次幂等地写入统一账本（M4.1）。

边界：
- 只接受 ``status='committed'`` 的批次；不联网、不重复取数。
- 只允许已启用、已绑定分公司、且已完成 ``mode='online'`` 线上切换的仓库；
  批次提交时间不得早于该仓最近一次线上切换完成时间。
- 每个批次最多成功落账一次；同 query+warehouse 只接受创建顺序不早于、窗口截止不早于
  “已落账批次”的批次，防止窗口重跑/网络重试把旧快照盖到新状态上。
- 一个批次的主库写入在一个 BEGIN IMMEDIATE 事务内完成：账本写入与 dm_ledger_applies
  审计同进同退。重的只读工作（读暂存正文、逐行比对算差异）都在事务外完成
  （M1 两阶段落账）：先 prepare_dm_apply 生成写入计划，再在写事务里 write_dm_plan
  分批执行；写事务不碰暂存库。终态冻结、旧行只读规则沿用 backend.dm_ledger；
  线上切换完成后增量只更新已接管的 DM 行或插入新 DM 行，不再接管任何 legacy 旧行。
"""
from __future__ import annotations

import json
import time

from backend import dm_ledger
from backend.core import db
from backend.core import snapshots as snapshot_store
from backend.dm_sync import ledger as dm_sync_ledger
from backend.dm_sync import nodes as sync_nodes
from backend.dm_sync.timewindow import format_utc, normalize_utc_offset, window_to_utc

QUERY_TABLES = {
    dm_ledger.QUERY_SHIP: dm_ledger.SHIP_TABLE,
    dm_ledger.QUERY_INBOUND: dm_ledger.INBOUND_TABLE,
}


def _fail(message, status=409):
    raise dm_sync_ledger.LedgerError(status, message)


def _need(condition, message, status=409):
    if not condition:
        _fail(message, status)


def _json_value(raw, label, expected_type):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        _fail("%s 不是合法 JSON：%s" % (label, str(exc)[:160]), 422)
    _need(isinstance(value, expected_type), "%s 类型不正确" % label, 422)
    return value


def _int_value(raw, label):
    try:
        return int(raw)
    except (TypeError, ValueError):
        _fail("%s 必须是整数：%r" % (label, raw), 422)


def _touch_meta_max(conn, key, value):
    """meta 里记录“最近一次发运落账时间”：只前进不后退（格式与 now_str 相同可直接比较）。"""
    old = db.get_meta(conn, key, "") or ""
    if value > old:
        db.set_meta(conn, key, value)


def _applied_row(conn, run_id):
    row = conn.execute(
        "SELECT * FROM dm_ledger_applies WHERE run_id=?",
        (run_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _apply_response(row, duplicate):
    try:
        counts = json.loads(row.get("counts_json") or "{}")
    except (TypeError, ValueError):
        counts = {}
    return {
        "ok": True,
        "status": "applied",
        "duplicate": bool(duplicate),
        "run_id": row["run_id"],
        "batch_rowid": row["batch_rowid"],
        "query_code": row["query_code"],
        "warehouse_code": row["warehouse_code"],
        "window_start": row["window_start"],
        "window_end": row["window_end"],
        "schedule_utc_offset": row.get("schedule_utc_offset") or "",
        "committed_at": row["committed_at"],
        "applied_at": row["applied_at"],
        "applied_by": row.get("applied_by") or "",
        "counts": counts,
    }


def get_apply(conn, run_id):
    """只读查询某批次的落账审计记录；未落账返回 None。"""
    row = _applied_row(conn, str(run_id or "").strip())
    return _apply_response(row, duplicate=False) if row is not None else None


def list_applies(conn, warehouse_code=None, query_code=None, limit=50):
    """最近落账记录（只读，供运维核对）。"""
    where = []
    params = []
    if warehouse_code:
        where.append("warehouse_code=?")
        params.append(warehouse_code)
    if query_code:
        where.append("query_code=?")
        params.append(query_code)
    sql = "SELECT * FROM dm_ledger_applies"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY applied_at DESC, batch_rowid DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    return [_apply_response(dict(row), duplicate=False) for row in conn.execute(sql, params)]


def _load_batch(conn, run_id):
    row = conn.execute(
        "SELECT rowid AS batch_rowid, * FROM dm_sync_batches WHERE run_id=?",
        (run_id,),
    ).fetchone()
    _need(row is not None, "批次不存在：%s" % run_id, 404)
    return dict(row)


def _validate_manifest(batch):
    """核对批次存储的 manifest/columns/key_fields 与查询定义自洽。"""
    query_code = batch["query_code"]
    manifest = _json_value(batch.get("manifest_json"), "批次 manifest", dict)
    columns = _json_value(batch.get("columns_json"), "批次 columns", list)
    key_fields = _json_value(batch.get("key_fields_json"), "批次 key_fields", list)
    _need(manifest.get("code") == query_code, "批次 manifest.code 与 query_code 不一致", 422)
    _need(manifest.get("mode") == batch.get("mode"), "批次 manifest.mode 不一致", 422)
    _need(manifest.get("key_fields") == key_fields, "批次 manifest.key_fields 不一致", 422)
    _need(manifest.get("columns") == columns, "批次 manifest.columns 不一致", 422)
    _need(key_fields, "批次 manifest 缺少 key_fields", 422)
    if batch.get("mode") == "snapshot_only":
        spec = snapshot_store.DATASETS.get(query_code)
        _need(spec is not None, "未知快照数据集：%s" % query_code, 422)
        _need(manifest.get("mode") == "snapshot_only", "快照 manifest.mode 不一致", 422)
        _need(not manifest.get("target_table") and not (batch.get("target_table") or ""),
              "snapshot_only 不应声明 target_table", 422)
        spec_columns = list(spec["columns"])
        optional = set(spec.get("optional_columns") or ())
        required = set(spec_columns) - optional
        column_set = set(columns)
        _need(len(columns) == len(column_set), "快照 columns 存在重复字段", 422)
        # 兼容旧版同步机：其 manifest 可能缺少后加的 optional_columns（如 asn_status/asn_open_qty）。
        _need(column_set <= set(spec_columns) and required <= column_set,
              "快照 columns 与数据集定义不一致", 422)
        _need(key_fields == spec["key_fields"], "快照 key_fields 与数据集定义不一致", 422)
        return manifest
    _need(query_code in QUERY_TABLES, "未知查询：%s" % query_code, 422)
    expected_table = QUERY_TABLES[query_code]
    _need(manifest.get("target_table") == expected_table, "批次 manifest.target_table 不匹配", 422)
    _need((batch.get("target_table") or None) == expected_table, "批次 target_table 不匹配", 422)
    return manifest


def _load_rows(conn, batch):
    """从已提交批次读回规范化行，并核对行号、行数、整批摘要。"""
    run_id = batch["run_id"]
    stored = _int_value(batch.get("stored_rows"), "stored_rows")
    expected = _int_value(batch.get("expected_rows"), "expected_rows")
    _need(stored == expected, "批次 stored_rows 与 expected_rows 不一致", 409)
    rows = []
    stage = db.staging_connect()
    cursor = stage.execute(
        "SELECT row_index, row_json FROM dm_sync_rows WHERE run_id=? ORDER BY row_index",
        (run_id,),
    )
    for index, item in enumerate(cursor):
        _need(_int_value(item["row_index"], "row_index") == index,
              "批次行号不连续（期望 %s）" % index, 409)
        rows.append(_json_value(item["row_json"], "DM 行 %s" % index, dict))
    _need(len(rows) == stored,
          "批次行数与 stored_rows 不一致（暂存正文可能已被清理，请重新取数）：%d != %d"
          % (len(rows), stored), 409)
    actual_digest = dm_sync_ledger.rows_digest(rows)
    _need(actual_digest == batch.get("rows_sha256"), "批次数据摘要与提交摘要不一致", 409)
    return rows


def _validate_warehouse(conn, batch):
    warehouse_code = batch["warehouse_code"]
    query_code = batch["query_code"]
    wh = conn.execute(
        "SELECT code, enabled, branch_id, ds_id, schema_name FROM wh_warehouse WHERE code=?",
        (warehouse_code,),
    ).fetchone()
    _need(wh is not None, "仓库不存在：%s" % warehouse_code, 404)
    _need(int(wh["enabled"] or 0) == 1, "仓库未启用，拒绝增量落账：%s" % warehouse_code, 409)
    _need(wh["branch_id"] is not None, "仓库未绑定分公司，拒绝增量落账：%s" % warehouse_code, 409)
    _need(wh["schema_name"] == batch.get("schema_name")
          and _int_value(wh["ds_id"], "wh.ds_id") == _int_value(batch.get("ds_id"), "batch.ds_id"),
          "批次 schema/ds_id 与仓库配置不一致，拒绝增量落账", 409)
    cut = conn.execute(
        "SELECT id, completed_at FROM dm_cutover_runs "
        "WHERE warehouse_code=? AND status='completed' AND mode='online' "
        "ORDER BY id DESC LIMIT 1",
        (warehouse_code,),
    ).fetchone()
    _need(cut is not None, "仓库尚未完成线上切换，禁止增量落账：%s" % warehouse_code, 409)
    committed_at = str(batch.get("committed_at") or "")
    cut_at = str(cut["completed_at"] or "")
    _need(committed_at and cut_at, "批次提交时间或切换完成时间缺失，拒绝增量落账", 409)
    _need(committed_at >= cut_at, "批次提交早于最近一次线上切换完成时间，拒绝增量落账", 409)
    return wh


def _ensure_not_stale(conn, batch):
    last = conn.execute(
        "SELECT run_id, batch_rowid, window_end, schedule_utc_offset, applied_at FROM dm_ledger_applies "
        "WHERE query_code=? AND warehouse_code=? ORDER BY batch_rowid DESC LIMIT 1",
        (batch["query_code"], batch["warehouse_code"]),
    ).fetchone()
    if last is not None and int(batch["batch_rowid"]) < int(last["batch_rowid"]):
        _fail(
            "批次顺序过旧：该查询/仓库已落账更新的批次 %s（批次顺序 %s 早于 %s）"
            % (last["run_id"], batch["batch_rowid"], last["batch_rowid"]),
            409,
        )
    if last is not None:
        try:
            offset = normalize_utc_offset(batch.get("schedule_utc_offset"))
            last_offset = normalize_utc_offset(last["schedule_utc_offset"])
        except ValueError:
            _fail("批次日窗口时区非法，拒绝增量落账", 409)
        current_utc = window_to_utc(batch.get("window_end"), offset)
        last_utc = window_to_utc(last["window_end"], last_offset)
        if current_utc < last_utc:
            _fail(
                "批次窗口过旧：该查询/仓库已落账截止 %s (%s) 的批次 %s，本批截止 %s (%s) 更早"
                % (last["window_end"], format_utc(last_utc), last["run_id"],
                   batch.get("window_end"), format_utc(current_utc)),
                409,
            )


def apply_committed_batch(conn, run_id, applied_by="dm_sync", worker_node_id=None, worker_lease_token=None):
    """把一个 committed 批次增量落账；同批次重复调用返回首次结果，不重复写。"""
    started = time.perf_counter()
    run_id = str(run_id or "").strip()
    _need(run_id, "run_id 不能为空", 422)
    existing = _applied_row(conn, run_id)
    if existing is not None:
        return _apply_response(existing, duplicate=True)

    batch = _load_batch(conn, run_id)
    _need(batch["status"] == "committed",
          "仅 committed 批次可增量落账（当前状态：%s）" % batch["status"], 409)
    query_code = batch["query_code"]
    warehouse_code = batch["warehouse_code"]
    manifest = _validate_manifest(batch)
    rows = _load_rows(conn, batch)
    _validate_warehouse(conn, batch)
    try:
        schedule_utc_offset = normalize_utc_offset(batch.get("schedule_utc_offset"))
    except ValueError:
        _fail("批次日窗口时区非法，拒绝增量落账", 409)
    applied_by = str(applied_by or "dm_sync").strip()[:120] or "dm_sync"
    t_load = time.perf_counter()
    if batch.get("mode") == "snapshot_only":
        return _apply_snapshot_batch(conn, batch, rows, applied_by, started)
    # M1 两阶段落账：暂存正文已读入内存，逐行比对/生成写入计划在写事务外完成，
    # 主库只在下面的短事务里取得写锁并执行批量写入。
    plan = dm_ledger.prepare_dm_apply(
        conn, warehouse_code, query_code, rows, manifest,
        now=None, dry_run=False, takeover_legacy=False,
    )
    t_plan = time.perf_counter()

    with db.transaction(conn):
        sync_nodes.assert_write_allowed(conn, worker_node_id, worker_lease_token)
        # 双检：可能在上面的只读校验期间另一连接已落账同一批次。
        existing = _applied_row(conn, run_id)
        if existing is not None:
            return _apply_response(existing, duplicate=True)
        _ensure_not_stale(conn, batch)
        # 取得写锁后再核对一次切换/提交时间，避免与运维重切并发。
        _validate_warehouse(conn, batch)
        now = plan["now"]
        try:
            counts = dm_ledger.write_dm_plan(conn, plan)
        except dm_ledger.LedgerError as exc:
            raise dm_sync_ledger.LedgerError(409, "增量落账被拒绝：%s" % exc) from None
        _need(not counts.get("conflicts"), "增量落账出现键冲突，已回滚", 409)
        conn.execute(
            "INSERT INTO dm_ledger_applies(run_id, batch_rowid, query_code, warehouse_code, "
            "window_start, window_end, schedule_utc_offset, committed_at, applied_at, applied_by, counts_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, int(batch["batch_rowid"]), query_code, warehouse_code,
                batch["window_start"], batch["window_end"], schedule_utc_offset, batch["committed_at"],
                now, applied_by, json.dumps(counts, ensure_ascii=False),
            ),
        )
        if query_code == dm_ledger.QUERY_SHIP:
            # 侧栏「出库数据更新」读这个时间：即使本批全部行与库内相同（未写任何行），
            # 也代表该仓发运数据刚完成一次落账核对。
            _touch_meta_max(conn, "ship_applied_at:" + warehouse_code, now)
            _touch_meta_max(conn, "ship_applied_at", now)
        saved = _applied_row(conn, run_id)
    done = time.perf_counter()
    # 主库提交成功后再删除暂存正文（审计只需批次摘要与落账计数；重复 apply 直接
    # 返回审计里的首次结果，不再读正文）。回滚/失败时主库事务回滚，正文保留，仍可
    # 同窗口重放；暂存清理失败不影响落账结果，TTL/启动清理会兜底。
    try:
        dm_sync_ledger._drop_staging_run(db.staging_connect(), run_id)
    except Exception as exc:  # noqa: BLE001 - 落账已成功，清理失败只记录
        try:
            db.log("增量落账后清理暂存正文失败 run_id=%s：%s" % (run_id, str(exc)[:160]))
        except Exception:  # noqa: BLE001
            pass
    try:
        db.log(
            "增量落账 %s %s run_id=%s 行数=%d 更新=%s 未变=%s 新增=%s 加载=%.0fms 计划=%.0fms 写阶段=%.0fms 总计=%.0fms"
            % (
                query_code, warehouse_code, run_id, len(rows),
                counts.get("updated"), counts.get("unchanged"), counts.get("inserted"),
                (t_load - started) * 1000, (t_plan - t_load) * 1000,
                (done - t_plan) * 1000, (done - started) * 1000,
            )
        )
    except Exception:  # noqa: BLE001 - 日志失败不影响落账结果
        pass
    return _apply_response(saved, duplicate=False)


def _apply_snapshot_batch(conn, batch, rows, applied_by, started):
    """状态快照整仓替换：快照库先提交，主库审计/幂等标记后提交。

    两库无法共享事务：主库提交失败时同批次可重放，快照替换本身幂等（同键同值）；
    绝不出现主库已记 applied 而快照未写入的情况。重复 apply 在入口即返回首次结果。
    """
    run_id = batch["run_id"]
    query_code = batch["query_code"]
    warehouse_code = batch["warehouse_code"]
    now = db.now_str()
    try:
        with db.transaction(conn):
            existing = _applied_row(conn, run_id)
            if existing is not None:
                return _apply_response(existing, duplicate=True)
            _ensure_not_stale(conn, batch)
            _validate_warehouse(conn, batch)
            try:
                counts = snapshot_store.replace_snapshot(query_code, warehouse_code, rows, batch)
            except snapshot_store.SnapshotError as exc:
                _fail("快照落账被拒绝：%s" % exc, 409)
            conn.execute(
                "INSERT INTO dm_ledger_applies(run_id, batch_rowid, query_code, warehouse_code, "
                "window_start, window_end, schedule_utc_offset, committed_at, applied_at, applied_by, counts_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id, int(batch["batch_rowid"]), query_code, warehouse_code,
                    batch["window_start"], batch["window_end"],
                    batch.get("schedule_utc_offset") or "+08:00", batch["committed_at"],
                    now, applied_by, json.dumps(counts, ensure_ascii=False),
                ),
            )
            saved = _applied_row(conn, run_id)
    except dm_sync_ledger.LedgerError:
        raise
    try:
        dm_sync_ledger._drop_staging_run(db.staging_connect(), run_id)
    except Exception as exc:  # noqa: BLE001 - 落账已成功，清理失败只记录
        try:
            db.log("快照落账后清理暂存正文失败 run_id=%s：%s" % (run_id, str(exc)[:160]))
        except Exception:  # noqa: BLE001
            pass
    try:
        db.log("快照落账 %s %s run_id=%s 行数=%d 耗时=%.0fms" % (
            query_code, warehouse_code, run_id, len(rows), (time.perf_counter() - started) * 1000))
    except Exception:  # noqa: BLE001
        pass
    return _apply_response(saved, duplicate=False)
