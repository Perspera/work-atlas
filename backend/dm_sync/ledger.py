# -*- coding: utf-8 -*-
"""DM 同步批次台账（M1，只写 dm_* 表，绝不触碰旧账本/旧页面查询）。

一个批次的状态机：
    staging --(finalize 校验全部通过)--> committed
    staging --(finalize 校验失败 / 机器人回报失败)--> failed

- create 幂等：run_id 相同且全部创建参数相同 -> 返回原批次；参数不同 -> 409。
- chunk 幂等：同 run_id + chunk_index 且内容哈希相同 -> 返回 duplicate；不同 -> 409。
- finalize 校验分片连续覆盖、行数、规范化行哈希；失败也进入 failed，不会留下半批可见。
- `staging` / `failed` 的行不会出现在任何旧页面查询里。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import re
import time

from backend.core import db
from backend.dm_sync import nodes as sync_nodes
from backend.dm_sync.timewindow import effective_schedule_offset, normalize_utc_offset

MODES = ("snapshot_and_dataset", "snapshot_only")
BATCH_STATUSES = ("staging", "committed", "failed")
MAX_CHUNK_ROWS = 5000
MAX_EXPECTED_ROWS = 2_000_000
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,79}$")
CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
WAREHOUSE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
TABLE_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
WINDOW_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class LedgerError(Exception):
    """业务/校验错误，Api 层转成 HTTP 状态与 error 文本。"""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def now_str():
    return db.now_str()


def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def rows_digest(rows):
    """与机器人端 rows_sha256 必须一致的规范哈希。"""
    return sha256_text(canonical_json(rows))


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _need(cond, message, status=400):
    if not cond:
        raise LedgerError(status, message)


def _window_ok(value):
    if not isinstance(value, str) or not WINDOW_RE.match(value):
        return False
    try:
        _dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return True


def _validate_run_id(run_id):
    _need(isinstance(run_id, str) and RUN_ID_RE.match(run_id), "run_id 不合法（8-80 位字母数字及 _ . : -）")


def _validate_columns(columns):
    _need(isinstance(columns, list) and 1 <= len(columns) <= 256, "columns 必须是 1-256 个字段名")
    seen = set()
    for name in columns:
        _need(isinstance(name, str) and 1 <= len(name) <= 128 and name.strip() == name,
              "columns 中存在空字段名或首尾空白")
        _need(name not in seen, "columns 存在重复字段：%s" % name)
        seen.add(name)


def _validate_create(body, conn=None):
    _need(isinstance(body, dict), "请求体必须是 JSON 对象")
    run_id = body.get("run_id")
    _validate_run_id(run_id)
    query_code = body.get("query_code")
    _need(isinstance(query_code, str) and CODE_RE.match(query_code), "query_code 不合法")
    warehouse_code = body.get("warehouse_code")
    _need(isinstance(warehouse_code, str) and WAREHOUSE_RE.match(warehouse_code), "warehouse_code 不合法")
    schema_name = body.get("schema_name")
    _need(isinstance(schema_name, str) and SCHEMA_RE.match(schema_name), "schema_name 不合法")
    ds_id = body.get("ds_id")
    _need(_is_int(ds_id) and ds_id > 0, "ds_id 必须是正整数")
    mode = body.get("mode")
    _need(mode in MODES, "mode 必须是 snapshot_and_dataset 或 snapshot_only")
    target_table = body.get("target_table")
    if mode == "snapshot_and_dataset":
        _need(isinstance(target_table, str) and TABLE_RE.match(target_table),
              "snapshot_and_dataset 必须提供合法 target_table")
    else:
        _need(target_table in (None, ""), "snapshot_only 不应提供 target_table")
        target_table = None
    window_start = body.get("window_start")
    window_end = body.get("window_end")
    _need(_window_ok(window_start) and _window_ok(window_end),
          "window_start/window_end 必须形如 YYYY-MM-DD HH:MM:SS")
    _need(window_start < window_end, "window_start 必须早于 window_end")
    raw_offset = body.get("schedule_utc_offset")
    if raw_offset is None:
        raw_offset = effective_schedule_offset(conn) if conn is not None else "+08:00"
    try:
        schedule_utc_offset = normalize_utc_offset(raw_offset)
    except ValueError as exc:
        raise LedgerError(400, str(exc))
    expected_rows = body.get("expected_rows")
    _need(_is_int(expected_rows) and 0 <= expected_rows <= MAX_EXPECTED_ROWS,
          "expected_rows 必须是 0-%d 的整数" % MAX_EXPECTED_ROWS)
    total_chunks = body.get("total_chunks")
    _need(_is_int(total_chunks) and 0 <= total_chunks <= 100000, "total_chunks 不合法")
    if expected_rows == 0:
        _need(total_chunks == 0, "expected_rows=0 时 total_chunks 必须为 0")
    else:
        _need(1 <= total_chunks <= expected_rows, "total_chunks 必须满足 1 <= total_chunks <= expected_rows")
    rows_sha256 = body.get("rows_sha256")
    _need(isinstance(rows_sha256, str) and HEX64_RE.match(rows_sha256), "rows_sha256 必须是 64 位小写十六进制")
    columns = body.get("columns")
    _validate_columns(columns)
    key_fields = body.get("key_fields")
    _need(isinstance(key_fields, list) and len(key_fields) > 0, "key_fields 必须是非空数组")
    for name in key_fields:
        _need(isinstance(name, str) and name in columns, "key_fields 必须来自 columns：%s" % name)
    _need(len(set(key_fields)) == len(key_fields), "key_fields 不能重复")
    catalog = body.get("catalog")
    _need(isinstance(catalog, dict), "catalog 必须是 manifest JSON 对象")
    _need(catalog.get("code") == query_code, "catalog.code 与 query_code 不一致")
    _need(catalog.get("ds_id") == ds_id, "catalog.ds_id 与 ds_id 不一致")
    _need(catalog.get("mode") == mode, "catalog.mode 与 mode 不一致")
    _need(catalog.get("columns") == columns, "catalog.columns 与 columns 不一致")
    _need(catalog.get("key_fields") == key_fields, "catalog.key_fields 与 key_fields 不一致")
    _need(catalog.get("target_table") in (target_table, None, ""), "catalog.target_table 与 target_table 不一致")
    manifest_json = canonical_json(catalog)
    return {
        "run_id": run_id,
        "query_code": query_code,
        "warehouse_code": warehouse_code,
        "schema_name": schema_name,
        "ds_id": ds_id,
        "mode": mode,
        "target_table": target_table,
        "window_start": window_start,
        "window_end": window_end,
        "schedule_utc_offset": schedule_utc_offset,
        "expected_rows": expected_rows,
        "total_chunks": total_chunks,
        "rows_sha256": rows_sha256,
        "columns": columns,
        "key_fields": key_fields,
        "catalog": catalog,
        "manifest_json": manifest_json,
        "manifest_sha256": sha256_text(manifest_json),
    }


_BATCH_FIELDS = (
    "run_id", "query_code", "warehouse_code", "schema_name", "ds_id", "mode", "target_table",
    "window_start", "window_end", "schedule_utc_offset", "expected_rows", "total_chunks", "rows_sha256",
    "stored_rows", "received_chunks", "status", "error", "created_at", "updated_at", "committed_at",
)


def _batch_summary(row):
    return {name: row[name] for name in _BATCH_FIELDS}


def _batch_detail(row):
    out = _batch_summary(row)
    out["columns"] = json.loads(row["columns_json"])
    out["key_fields"] = json.loads(row["key_fields_json"])
    out["manifest"] = json.loads(row["manifest_json"])
    out["manifest_sha256"] = row["manifest_sha256"]
    return out


def _chunk_indices(conn, run_id):
    rows = conn.execute(
        "SELECT chunk_index FROM dm_sync_chunks WHERE run_id=? ORDER BY chunk_index", (run_id,)
    ).fetchall()
    return [int(r["chunk_index"]) for r in rows]


def _state_attempt(conn, query_code, warehouse_code, run_id, now):
    """创建批次时只更新“最近尝试/最近批次”，不动成功时间与失败计数。"""
    conn.execute(
        """
        INSERT INTO dm_sync_state
            (query_code, warehouse_code, last_attempt_at, last_success_at, last_error,
             consecutive_failures, last_run_id, updated_at)
        VALUES (?, ?, ?, NULL, '', 0, ?, ?)
        ON CONFLICT(query_code, warehouse_code) DO UPDATE SET
            last_attempt_at=excluded.last_attempt_at,
            last_run_id=excluded.last_run_id,
            updated_at=excluded.updated_at
        """,
        (query_code, warehouse_code, now, run_id, now),
    )


def _state_failure(conn, query_code, warehouse_code, run_id, message, now):
    conn.execute(
        """
        INSERT INTO dm_sync_state
            (query_code, warehouse_code, last_attempt_at, last_success_at, last_error,
             consecutive_failures, last_run_id, updated_at)
        VALUES (?, ?, ?, NULL, ?, 1, ?, ?)
        ON CONFLICT(query_code, warehouse_code) DO UPDATE SET
            last_attempt_at=excluded.last_attempt_at,
            last_error=excluded.last_error,
            consecutive_failures=dm_sync_state.consecutive_failures + 1,
            last_run_id=COALESCE(excluded.last_run_id, dm_sync_state.last_run_id),
            updated_at=excluded.updated_at
        """,
        (query_code, warehouse_code, now, message, run_id, now),
    )


def create_batch(conn, body, worker_node_id=None, worker_lease_token=None):
    data = _validate_create(body, conn)
    now = now_str()
    run_id = data["run_id"]
    with db.transaction(conn):
        sync_nodes.assert_write_allowed(conn, worker_node_id, worker_lease_token)
        existing = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
        if existing is not None:
            same_cols = (
                "query_code", "warehouse_code", "schema_name", "ds_id", "mode", "target_table",
                "window_start", "window_end", "schedule_utc_offset", "expected_rows", "total_chunks", "rows_sha256",
                "columns_json", "key_fields_json", "manifest_sha256",
            )
            old = {name: existing[name] for name in same_cols}
            new = {
                "query_code": data["query_code"], "warehouse_code": data["warehouse_code"],
                "schema_name": data["schema_name"], "ds_id": data["ds_id"], "mode": data["mode"],
                "target_table": data["target_table"], "window_start": data["window_start"],
                "window_end": data["window_end"],
                # 老版机器人不传时区：同 run_id 重试时沿用已保存值，避免切换配置后把原样重试误判为冲突。
                "schedule_utc_offset": (data["schedule_utc_offset"]
                                        if body.get("schedule_utc_offset") is not None
                                        else existing["schedule_utc_offset"]),
                "expected_rows": data["expected_rows"],
                "total_chunks": data["total_chunks"], "rows_sha256": data["rows_sha256"],
                "columns_json": json.dumps(data["columns"], ensure_ascii=False, separators=(",", ":")),
                "key_fields_json": json.dumps(data["key_fields"], ensure_ascii=False, separators=(",", ":")),
                "manifest_sha256": data["manifest_sha256"],
            }
            _need(old == new, "run_id 已存在且创建参数不同", 409)
            result = _batch_summary(existing)
            result["duplicate"] = True
            result["received_chunk_indices"] = (
                _chunk_indices(db.staging_connect(), run_id) if existing["status"] == "staging" else []
            )
            return result

        conn.execute(
            """
            INSERT INTO dm_query_catalog
                (query_code, name, mode, manifest_json, manifest_sha256, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(query_code) DO UPDATE SET
                name=excluded.name,
                mode=excluded.mode,
                manifest_json=excluded.manifest_json,
                manifest_sha256=excluded.manifest_sha256,
                updated_at=excluded.updated_at
            """,
            (
                data["query_code"], str(data["catalog"].get("name") or data["query_code"]),
                data["mode"], data["manifest_json"], data["manifest_sha256"], now,
            ),
        )
        conn.execute(
            """
            INSERT INTO dm_sync_batches
                (run_id, query_code, warehouse_code, schema_name, ds_id, mode, target_table,
                 window_start, window_end, schedule_utc_offset, expected_rows, total_chunks, rows_sha256,
                 stored_rows, received_chunks, status, error, created_at, updated_at, committed_at,
                 columns_json, key_fields_json, manifest_json, manifest_sha256)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'staging', '', ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                run_id, data["query_code"], data["warehouse_code"], data["schema_name"], data["ds_id"],
                data["mode"], data["target_table"], data["window_start"], data["window_end"],
                data["schedule_utc_offset"],
                data["expected_rows"], data["total_chunks"], data["rows_sha256"], now, now,
                json.dumps(data["columns"], ensure_ascii=False, separators=(",", ":")),
                json.dumps(data["key_fields"], ensure_ascii=False, separators=(",", ":")),
                data["manifest_json"], data["manifest_sha256"],
            ),
        )
        _state_attempt(conn, data["query_code"], data["warehouse_code"], run_id, now)
        result = _batch_summary(
            conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
        )
        result["duplicate"] = False
        result["received_chunk_indices"] = []
        return result


def _validate_chunk_rows(rows, columns, where):
    _need(isinstance(rows, list) and rows, "%s：rows 必须是非空数组" % where)
    _need(len(rows) <= MAX_CHUNK_ROWS, "%s：单个分片最多 %d 行" % (where, MAX_CHUNK_ROWS))
    expected = set(columns)
    canonical = []
    for i, row in enumerate(rows):
        _need(isinstance(row, dict), "%s：第 %d 行不是对象" % (where, i))
        _need(set(row.keys()) == expected, "%s：第 %d 行字段集合与批次 columns 不一致" % (where, i))
        clean = {}
        for col in columns:
            value = row[col]
            if value is None or isinstance(value, (str, bool, int)):
                clean[col] = value
            elif isinstance(value, float):
                _need(math.isfinite(value), "%s：第 %d 行 %s 不是有限数值" % (where, i, col))
                clean[col] = value
            else:
                raise LedgerError(422, "%s：第 %d 行 %s 不是 JSON 标量" % (where, i, col))
        canonical.append(clean)
    return canonical


def add_chunk(conn, run_id, body, worker_node_id=None, worker_lease_token=None):
    _validate_run_id(run_id)
    _need(isinstance(body, dict), "请求体必须是 JSON 对象")
    chunk_index = body.get("chunk_index")
    row_start = body.get("row_start")
    rows = body.get("rows")
    _need(_is_int(chunk_index) and chunk_index >= 0, "chunk_index 必须是非负整数")
    _need(_is_int(row_start) and row_start >= 0, "row_start 必须是非负整数")
    _need(isinstance(rows, list) and len(rows) > 0, "rows 必须是非空数组")
    now = now_str()
    row_count = len(rows)

    # 行校验、规范化 JSON 与 sha256 都放在写事务之外（读快照即可）：写锁只覆盖最后
    # 插入分片、更新计数的一瞬间，不再一边做重活一边占着全库唯一的写锁。
    batch = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
    _need(batch is not None, "批次不存在", 404)
    _need(batch["status"] == "staging", "批次状态为 %s，不能继续写分片" % batch["status"], 409)
    _need(chunk_index < batch["total_chunks"], "chunk_index 超出 total_chunks", 422)
    _need(row_start + row_count <= batch["expected_rows"], "分片行范围超出 expected_rows", 422)
    columns = json.loads(batch["columns_json"])
    clean = _validate_chunk_rows(rows, columns, "chunk %d" % chunk_index)
    rows_json = canonical_json(clean)
    digest = sha256_text(rows_json)

    # 暂存正文写入独立暂存库（主库只留 batches/审计，避免 14MB/批的正文拖慢主库备份）。
    # 两个库无法共用一个原子事务，所以顺序固定为：
    #   1) 暂存库事务内做幂等/重叠判定并写分片（BEGIN IMMEDIATE 串行化并发分片写入）；
    #   2) 主库事务内复核批次仍是 staging 并更新 received_chunks/stored_rows；
    #   3) 第 2 步失败（批次已 finalize/failed 等）时补偿删除刚写的分片并抛出原错误。
    stage = db.staging_connect()
    duplicate = False
    with db.transaction(stage):
        old = stage.execute(
            "SELECT * FROM dm_sync_chunks WHERE run_id=? AND chunk_index=?", (run_id, chunk_index)
        ).fetchone()
        if old is not None:
            if (old["row_start"] == row_start and old["row_count"] == row_count
                    and old["rows_sha256"] == digest):
                duplicate = True
            else:
                raise LedgerError(409, "分片 %d 已存在且内容不同" % chunk_index)
        else:
            overlap = stage.execute(
                "SELECT chunk_index FROM dm_sync_chunks WHERE run_id=? AND row_start < ? "
                "AND row_start + row_count > ? LIMIT 1",
                (run_id, row_start + row_count, row_start),
            ).fetchone()
            _need(overlap is None, "分片行范围与已收分片 %s 重叠" % (overlap["chunk_index"] if overlap else ""), 409)
            stage.execute(
                "INSERT INTO dm_sync_chunks (run_id, chunk_index, row_start, row_count, rows_sha256, rows_json, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, chunk_index, row_start, row_count, digest, rows_json, now),
            )
        stats = stage.execute(
            "SELECT COUNT(*) AS chunks, COALESCE(SUM(row_count), 0) AS rows FROM dm_sync_chunks WHERE run_id=?",
            (run_id,),
        ).fetchone()
    try:
        with db.transaction(conn):
            sync_nodes.assert_write_allowed(conn, worker_node_id, worker_lease_token)
            # 进主库写事务后复核批次状态，避免与 finalize / 失败标记并发时写进已关闭的批次。
            batch = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
            _need(batch is not None, "批次不存在", 404)
            _need(batch["status"] == "staging", "批次状态为 %s，不能继续写分片" % batch["status"], 409)
            conn.execute(
                "UPDATE dm_sync_batches SET received_chunks=?, stored_rows=?, updated_at=? WHERE run_id=?",
                (stats["chunks"], stats["rows"], now, run_id),
            )
    except Exception:
        if not duplicate:
            try:
                with db.transaction(stage):
                    stage.execute(
                        "DELETE FROM dm_sync_chunks WHERE run_id=? AND chunk_index=?", (run_id, chunk_index)
                    )
            except Exception:
                pass
        raise
    return {
        "ok": True, "run_id": run_id, "chunk_index": chunk_index, "row_start": row_start,
        "row_count": row_count, "rows_sha256": digest,
        "received_chunks": stats["chunks"], "stored_rows": stats["rows"], "duplicate": duplicate,
    }


def _drop_staging_run(stage, run_id):
    """尽力删除暂存库里某批次的 rows/chunks（失败批次/已落账批次的正文不再需要）。"""
    try:
        with db.transaction(stage):
            stage.execute("DELETE FROM dm_sync_rows WHERE run_id=?", (run_id,))
            stage.execute("DELETE FROM dm_sync_chunks WHERE run_id=?", (run_id,))
    except Exception:
        pass


def _fail_staging(conn, batch, message, now):
    conn.execute(
        "UPDATE dm_sync_batches SET status='failed', error=?, updated_at=? WHERE run_id=? AND status='staging'",
        (message, now, batch["run_id"]),
    )
    _state_failure(conn, batch["query_code"], batch["warehouse_code"], batch["run_id"], message, now)


def finalize_batch(conn, run_id, body, worker_node_id=None, worker_lease_token=None):
    _valid_run = isinstance(run_id, str) and RUN_ID_RE.match(run_id)
    _need(_valid_run, "run_id 不合法")
    _need(isinstance(body, dict), "请求体必须是 JSON 对象")
    now = now_str()

    def _committed_response(batch_row):
        # 幂等提交：返回已提交信息，但不能用不同的声明数据覆盖。
        if "rows_sha256" in body:
            _need(body.get("rows_sha256") == batch_row["rows_sha256"], "批次已提交，rows_sha256 不一致", 409)
        if "row_count" in body:
            _need(body.get("row_count") == batch_row["expected_rows"], "批次已提交，行数不一致", 409)
        return {
            "run_id": run_id, "status": "committed", "duplicate": True,
            "stored_rows": batch_row["stored_rows"], "rows_sha256": batch_row["rows_sha256"],
            "committed_at": batch_row["committed_at"],
        }

    def _check_status(row):
        if row["status"] == "committed":
            return _committed_response(row)
        if row["status"] == "failed":
            raise LedgerError(409, "批次已失败，不能提交：%s" % row["error"])
        return None

    # ---- 写事务之外：声明校验、分片解析与整批摘要（重活不再占着写锁）----
    batch = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
    _need(batch is not None, "批次不存在", 404)
    early = _check_status(batch)
    if early is not None:
        return early

    failure = None
    # 可选的提交声明必须与 create 一致。
    provided_count = body.get("row_count", body.get("expected_rows"))
    if provided_count is not None and provided_count != batch["expected_rows"]:
        failure = "finalize 行数与 create.expected_rows 不一致"
    if failure is None and "total_chunks" in body and body.get("total_chunks") != batch["total_chunks"]:
        failure = "finalize total_chunks 与 create 不一致"
    if failure is None and "rows_sha256" in body and body.get("rows_sha256") != batch["rows_sha256"]:
        failure = "finalize rows_sha256 与 create 不一致"

    stage = db.staging_connect()
    chunks = stage.execute(
        "SELECT chunk_index, row_start, row_count, rows_sha256, rows_json FROM dm_sync_chunks "
        "WHERE run_id=? ORDER BY chunk_index",
        (run_id,),
    ).fetchall()
    rows = []
    expected_start = 0
    if failure is None and len(chunks) != batch["total_chunks"]:
        failure = "分片数不完整：期望 %d，收到 %d" % (batch["total_chunks"], len(chunks))
    if failure is None:
        for pos, chunk in enumerate(chunks):
            if chunk["chunk_index"] != pos:
                failure = "分片编号不连续：缺少分片 %d" % pos
                break
            if chunk["row_start"] != expected_start:
                failure = "分片 %d 起始行应为 %d，实际 %d" % (pos, expected_start, chunk["row_start"])
                break
            try:
                chunk_rows = json.loads(chunk["rows_json"])
            except Exception:
                failure = "分片 %d 的行数据损坏" % pos
                break
            if not isinstance(chunk_rows, list) or len(chunk_rows) != chunk["row_count"]:
                failure = "分片 %d 行数与登记不一致" % pos
                break
            if sha256_text(chunk["rows_json"]) != chunk["rows_sha256"]:
                failure = "分片 %d 的行哈希不一致" % pos
                break
            rows.extend(chunk_rows)
            expected_start += chunk["row_count"]
    if failure is None and len(rows) != batch["expected_rows"]:
        failure = "最终行数不一致：期望 %d，收到 %d" % (batch["expected_rows"], len(rows))
    digest = None
    if failure is None:
        digest = rows_digest(rows)
        if digest != batch["rows_sha256"]:
            failure = "整批 rows_sha256 校验失败"

    # ---- 写事务：只做状态复核 + 落库/失败标记 ----
    if failure is not None:
        with db.transaction(conn):
            sync_nodes.assert_write_allowed(conn, worker_node_id, worker_lease_token)
            current = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
            _need(current is not None, "批次不存在", 404)
            early = _check_status(current)
            if early is not None:
                return early
            _fail_staging(conn, current, failure, now)
        # 校验失败的批次正文不再需要，释放暂存空间（best-effort）。
        _drop_staging_run(stage, run_id)
        # 走到这里说明 finalize 校验失败；事务已提交为 failed，再向机器人报 422。
        raise LedgerError(422, failure or "finalize 校验失败")

    # 暂存库：先把规范化行正文写成 rows（不动 chunks 里的原文，主库提交失败时还可重试）。
    row_params = [(run_id, i, canonical_json(row)) for i, row in enumerate(rows)]
    with db.transaction(stage):
        stage.execute("DELETE FROM dm_sync_rows WHERE run_id=?", (run_id,))
        for start in range(0, len(row_params), 500):
            stage.executemany(
                "INSERT INTO dm_sync_rows (run_id, row_index, row_json) VALUES (?, ?, ?)",
                row_params[start:start + 500],
            )

    with db.transaction(conn):
        sync_nodes.assert_write_allowed(conn, worker_node_id, worker_lease_token)
        current = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
        _need(current is not None, "批次不存在", 404)
        early = _check_status(current)
        if early is not None:
            return early
        # 校验期间不应再有分片写入；数量变了说明和并发写入撞上，让机器人重试。
        chunk_total = stage.execute(
            "SELECT COUNT(*) AS c FROM dm_sync_chunks WHERE run_id=?", (run_id,)
        ).fetchone()["c"]
        _need(chunk_total == len(chunks), "分片在提交校验期间发生变化，请重试", 409)
        conn.execute(
            "UPDATE dm_sync_batches SET status='committed', stored_rows=?, received_chunks=?, "
            "error='', updated_at=?, committed_at=? WHERE run_id=?",
            (len(rows), len(chunks), now, now, run_id),
        )
        conn.execute(
            """
            INSERT INTO dm_sync_state
                (query_code, warehouse_code, last_attempt_at, last_success_at, last_error,
                 consecutive_failures, last_run_id, updated_at)
            VALUES (?, ?, ?, ?, '', 0, ?, ?)
            ON CONFLICT(query_code, warehouse_code) DO UPDATE SET
                last_attempt_at=excluded.last_attempt_at,
                last_success_at=excluded.last_success_at,
                last_error='',
                consecutive_failures=0,
                last_run_id=excluded.last_run_id,
                updated_at=excluded.updated_at
            """,
            (
                current["query_code"], current["warehouse_code"], now, now, run_id, now,
            ),
        )
    # 主库已提交为 committed：释放暂存分片中的行原文（元数据/哈希仍保留供审计）。
    try:
        with db.transaction(stage):
            stage.execute("UPDATE dm_sync_chunks SET rows_json='' WHERE run_id=?", (run_id,))
    except Exception:
        pass
    return {
        "run_id": run_id, "status": "committed", "duplicate": False,
        "stored_rows": len(rows), "rows_sha256": digest, "committed_at": now,
    }


def record_failure(conn, body, worker_node_id=None, worker_lease_token=None):
    _need(isinstance(body, dict), "请求体必须是 JSON 对象")
    query_code = body.get("query_code")
    warehouse_code = body.get("warehouse_code")
    _need(isinstance(query_code, str) and CODE_RE.match(query_code), "query_code 不合法")
    _need(isinstance(warehouse_code, str) and WAREHOUSE_RE.match(warehouse_code), "warehouse_code 不合法")
    run_id = body.get("run_id")
    if run_id not in (None, ""):
        _validate_run_id(run_id)
    else:
        run_id = None
    message = str(body.get("error") or "").strip()
    _need(bool(message), "error 不能为空")
    message = message[:1000]
    now = now_str()
    drop_run = None
    result = None
    with db.transaction(conn):
        sync_nodes.assert_write_allowed(conn, worker_node_id, worker_lease_token)
        if run_id:
            batch = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
            if batch is not None:
                _need(batch["query_code"] == query_code and batch["warehouse_code"] == warehouse_code,
                      "failures 的 query_code/warehouse_code 与该批次不一致", 409)
                if batch["status"] == "committed":
                    # 已提交的批次绝不因迟到的失败回报而回退。
                    result = {"ok": True, "run_id": run_id, "status": "committed", "ignored": True}
                elif batch["status"] == "staging":
                    conn.execute(
                        "UPDATE dm_sync_batches SET status='failed', error=?, updated_at=? WHERE run_id=?",
                        (message, now, run_id),
                    )
                    _state_failure(conn, query_code, warehouse_code, run_id, message, now)
                    drop_run = run_id
                    result = {"ok": True, "run_id": run_id, "status": "failed"}
                else:
                    # 已是 failed：不重复累加失败次数。
                    result = {"ok": True, "run_id": run_id, "status": "failed", "duplicate": True}
        if result is None:
            _state_failure(conn, query_code, warehouse_code, run_id, message, now)
            result = {"ok": True, "run_id": run_id, "status": "failed"}
    if drop_run:
        _drop_staging_run(db.staging_connect(), drop_run)
    return result


def list_catalog(conn):
    rows = conn.execute(
        "SELECT query_code, name, mode, manifest_json, manifest_sha256, updated_at "
        "FROM dm_query_catalog ORDER BY query_code"
    ).fetchall()
    out = []
    for row in rows:
        item = {k: row[k] for k in ("query_code", "name", "mode", "manifest_sha256", "updated_at")}
        try:
            item["manifest"] = json.loads(row["manifest_json"])
        except Exception:
            item["manifest"] = None
        out.append(item)
    return out


def list_batches(conn, status=None, limit=100):
    limit = max(1, min(int(limit), 500))
    sql = "SELECT * FROM dm_sync_batches"
    params = []
    if status:
        _need(status in BATCH_STATUSES, "status 不合法")
        sql += " WHERE status=?"
        params.append(status)
    sql += " ORDER BY created_at DESC, run_id DESC LIMIT ?"
    params.append(limit)
    return [_batch_summary(row) for row in conn.execute(sql, params).fetchall()]


def get_batch(conn, run_id):
    _validate_run_id(run_id)
    row = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (run_id,)).fetchone()
    _need(row is not None, "批次不存在", 404)
    out = _batch_detail(row)
    chunks = db.staging_connect().execute(
        "SELECT chunk_index, row_start, row_count, rows_sha256, received_at "
        "FROM dm_sync_chunks WHERE run_id=? ORDER BY chunk_index",
        (run_id,),
    ).fetchall()
    out["chunks"] = [dict(c) for c in chunks]
    state = conn.execute(
        "SELECT * FROM dm_sync_state WHERE query_code=? AND warehouse_code=?",
        (row["query_code"], row["warehouse_code"]),
    ).fetchone()
    out["state"] = dict(state) if state is not None else None
    return out


def list_state(conn):
    rows = conn.execute(
        "SELECT * FROM dm_sync_state ORDER BY query_code, warehouse_code"
    ).fetchall()
    return [dict(r) for r in rows]


def _staged_run_ids(stage):
    ids = set()
    for table in ("dm_sync_rows", "dm_sync_chunks"):
        for r in stage.execute("SELECT DISTINCT run_id FROM " + table).fetchall():
            ids.add(r["run_id"])
    return ids


def _delete_staged_runs(stage, run_ids, chunk=2000, sleep_s=0.0):
    """按 run_id 小块删除暂存库里的 rows + chunks，返回 (触及批次数, 删行数, 删分片数)。"""
    touched = 0
    rows_deleted = 0
    chunks_deleted = 0
    for rid in sorted(run_ids):
        touched_this = False
        for table, key in (("dm_sync_rows", "rows_deleted"), ("dm_sync_chunks", "chunks_deleted")):
            while True:
                with db.transaction(stage):
                    cur = stage.execute(
                        "DELETE FROM " + table + " WHERE rowid IN ("
                        " SELECT rowid FROM " + table + " WHERE run_id=? LIMIT ?)",
                        (rid, int(chunk)),
                    )
                    n = cur.rowcount or 0
                if key == "rows_deleted":
                    rows_deleted += n
                else:
                    chunks_deleted += n
                if n:
                    touched_this = True
                if n < int(chunk):
                    break
                if sleep_s:
                    time.sleep(sleep_s)
        if touched_this:
            touched += 1
    return touched, rows_deleted, chunks_deleted


def cleanup_applied_rows(conn, chunk=2000, sleep_s=0.0):
    """删除已落账批次在暂存库里残留的 `dm_sync_rows` 正文与分片元数据。

    - 只删已有 `dm_ledger_applies` 审计的 run_id：已落账批次不再需要正文；
    - committed 但尚未落账的批次保留正文，供同窗口重放；
    - 按小块事务删除（默认 2000 行），每块之间可选 sleep，避免长时间占写锁。

    返回 {"run_ids": 涉及的批次数, "deleted": 删除行数}（另带 chunks_deleted）。
    """
    stage = db.staging_connect()
    applied = {r["run_id"] for r in conn.execute("SELECT run_id FROM dm_ledger_applies").fetchall()}
    targets = applied & _staged_run_ids(stage)
    if not targets:
        return {"run_ids": 0, "deleted": 0, "chunks_deleted": 0}
    touched, rows_deleted, chunks_deleted = _delete_staged_runs(stage, targets, chunk, sleep_s)
    return {"run_ids": touched, "deleted": rows_deleted, "chunks_deleted": chunks_deleted}


def cleanup_staging(conn, chunk=2000, sleep_s=0.0, staging_ttl_hours=2.0, committed_ttl_days=7.0):
    """统一清理暂存库正文（启动后台 + 夜间批处理共用；只动暂存正文，不删批次/账本摘要）。

    规则（施工版 §5.2）：
    - 已落账批次：rows + chunks 全删（apply 成功也会立即删一次，这里兜底）；
    - failed 批次：正文全删；
    - staging 超过 2 小时未提交：主库标记 failed 并清正文（设备离线留下的半批不会长期占盘）；
    - committed 未落账超过 7 天且窗口已早于当前：清正文留摘要（不可再 apply，等机器人重新取数）；
    返回统计字典，便于启动日志与对账。
    """
    stage = db.staging_connect()
    now = now_str()
    now_dt = _dt.datetime.now()
    staging_cut = (now_dt - _dt.timedelta(hours=float(staging_ttl_hours))).strftime("%Y-%m-%d %H:%M:%S")
    committed_cut = (now_dt - _dt.timedelta(days=float(committed_ttl_days))).strftime("%Y-%m-%d %H:%M:%S")

    batches = conn.execute(
        "SELECT run_id, status, created_at, committed_at, window_end FROM dm_sync_batches"
    ).fetchall()
    applied = {r["run_id"] for r in conn.execute("SELECT run_id FROM dm_ledger_applies").fetchall()}
    failed_ids = set()
    stale_staging_ids = set()
    expired_committed_ids = set()
    for b in batches:
        rid = b["run_id"]
        if rid in applied:
            continue
        if b["status"] == "failed":
            failed_ids.add(rid)
        elif b["status"] == "staging" and b["created_at"] and b["created_at"] < staging_cut:
            stale_staging_ids.add(rid)
        elif (b["status"] == "committed" and b["committed_at"] and b["committed_at"] < committed_cut
              and b["window_end"] and b["window_end"] < now):
            expired_committed_ids.add(rid)

    if stale_staging_ids:
        with db.transaction(conn):
            for rid in stale_staging_ids:
                conn.execute(
                    "UPDATE dm_sync_batches SET status='failed', error=?, updated_at=? "
                    "WHERE run_id=? AND status='staging'",
                    ("暂存超过 %.1f 小时未提交，已按 TTL 清理正文" % float(staging_ttl_hours), now, rid),
                )

    present = _staged_run_ids(stage)
    targets = (applied | failed_ids | stale_staging_ids | expired_committed_ids) & present
    touched, rows_deleted, chunks_deleted = _delete_staged_runs(stage, targets, chunk, sleep_s)
    return {
        "run_ids": touched, "deleted": rows_deleted, "chunks_deleted": chunks_deleted,
        "applied_cleaned": len(applied & present),
        "failed_cleaned": len(failed_ids & present),
        "stale_staging_expired": len(stale_staging_ids),
        "committed_expired": len(expired_committed_ids & present),
    }
