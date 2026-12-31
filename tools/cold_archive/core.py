# -*- coding: utf-8 -*-
"""M4 冷归档核心：按月导出原始行（jsonl.gz + manifest + sha256）、盘外确认、校验。

边界（施工版 §6.4）：
- 只归档 ship_lines / inbound_lines 的全部列；不归档 dm_* 暂存、pms_*、battery_*、
  plan_*、各类归档表、日志或文件正文。
- 源库用只读连接读取；只有归档账本 cold_archive_manifest 会被写。
- 不做自动上传、不做任何删除；cleanup 依赖日结 settle_state（后续阶段）。
- 盘外确认是操作人的登记（offsite_ack_at/by/copied_to），不是对远端拷贝的自动校验。
"""
import base64
import calendar
import datetime
import gzip
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import uuid

ALLOWED_TABLES = ("ship_lines", "inbound_lines")
SCHEMA_VERSION = 1
# 归档文件名里的短表名（施工版 §6.4：cold_WMWHSE1_ship_2026-12.jsonl.gz）
TABLE_SHORT = {"ship_lines": "ship", "inbound_lines": "inbound"}
MANIFEST_TABLE = "cold_archive_manifest"

MANIFEST_DDL = """
CREATE TABLE IF NOT EXISTS cold_archive_manifest (
  archive_id TEXT PRIMARY KEY,
  warehouse_code TEXT NOT NULL,
  table_name TEXT NOT NULL,
  month TEXT NOT NULL,
  period_start TEXT NOT NULL,
  period_end TEXT NOT NULL,
  file_name TEXT NOT NULL,
  file_path TEXT NOT NULL,
  row_count INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  schema_version INTEGER NOT NULL DEFAULT 1,
  columns_json TEXT NOT NULL,
  per_date_json TEXT NOT NULL,
  numeric_sums_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  retention_until TEXT,
  offsite_ack_at TEXT,
  offsite_ack_by TEXT,
  offsite_copied_to TEXT,
  deleted_at TEXT,
  voided_by TEXT,
  void_reason TEXT,
  replaced_by TEXT,
  replaces_archive_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_cold_archive_wh ON cold_archive_manifest(warehouse_code, table_name, month);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cold_archive_active
  ON cold_archive_manifest(warehouse_code, table_name, month) WHERE deleted_at IS NULL;
"""

# 旧库迁移：重导/作废元数据列（只增列，不删除、不改写既有行）。
MANIFEST_EXTRA_COLUMNS = (
    ("voided_by", "TEXT"),
    ("void_reason", "TEXT"),
    ("replaced_by", "TEXT"),
    ("replaces_archive_id", "TEXT"),
)


class ColdArchiveError(Exception):
    """可预期的业务错误（参数/门禁/文件问题），CLI 以退出码 2 结束。"""


def _now_str(now=None):
    if now is None:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(now, datetime.datetime):
        return now.strftime("%Y-%m-%d %H:%M:%S")
    return str(now)


def _month_bounds(month):
    if not isinstance(month, str) or not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ColdArchiveError("month 必须是 YYYY-MM，例如 2026-12")
    year, mon = int(month[:4]), int(month[5:7])
    if not (1 <= mon <= 12):
        raise ColdArchiveError("month 的月份必须在 01..12")
    start = "%04d-%02d-01" % (year, mon)
    nxt = datetime.date(year + 1, 1, 1) if mon == 12 else datetime.date(year, mon + 1, 1)
    return start, nxt.strftime("%Y-%m-%d")


def _retention_until(created_at):
    """created_at + 24 个月（默认保留期，施工版 §6.4）。"""
    dt = datetime.datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
    year = dt.year + 2
    day = min(dt.day, calendar.monthrange(year, dt.month)[1])
    return dt.replace(year=year, day=day).strftime("%Y-%m-%d %H:%M:%S")


def _connect_ro(db_path):
    if not os.path.exists(db_path):
        raise ColdArchiveError("数据库不存在：%s" % db_path)
    p = pathlib.Path(db_path).resolve()
    conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _connect_rw(db_path):
    if not os.path.exists(db_path):
        raise ColdArchiveError("数据库不存在：%s" % db_path)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(MANIFEST_DDL)
    _ensure_manifest_columns(conn)
    return conn


def _ensure_manifest_columns(conn):
    cols = set(r[1] for r in conn.execute("PRAGMA table_info(cold_archive_manifest)").fetchall())
    for name, decl in MANIFEST_EXTRA_COLUMNS:
        if name not in cols:
            try:
                conn.execute("ALTER TABLE cold_archive_manifest ADD COLUMN %s %s" % (name, decl))
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    conn.commit()


def _audit(conn, action, target, detail, by="", ts=None):
    conn.execute(
        "INSERT INTO audit_log(ts, user_id, username, ip, action, target, detail) VALUES(?,?,?,?,?,?,?)",
        (ts or _now_str(), None, by or "", "", action, target,
         json.dumps(detail, ensure_ascii=False, sort_keys=True)),
    )


def _validate_by(by):
    text = (by or "").strip()
    if not text:
        raise ColdArchiveError("操作人必填：请显式传 --by（写入 created_by/voided_by/audit_log）")
    if len(text) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ColdArchiveError("操作人不合法：长度需 <=128 且不得含控制字符")
    return text


def _validate_reason(reason):
    text = (reason or "").strip()
    if len(text) < 2:
        raise ColdArchiveError("作废/重导原因必填：请传 --reason（至少 2 个字符）")
    if len(text) > 500 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ColdArchiveError("原因不合法：长度需 <=500 且不得含换行/控制字符")
    return text


def _remove_archive_files(manifest):
    if not manifest:
        return
    for key in ("file_path", "manifest_file"):
        p = manifest.get(key)
        if p:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass


def _table_columns(conn, table):
    cols = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    if not cols:
        raise ColdArchiveError("源表不存在：%s" % table)
    names = [c[1] for c in cols]
    types = {c[1]: (c[2] or "") for c in cols}
    for need in ("warehouse_code", "biz_date"):
        if need not in types:
            raise ColdArchiveError("源表 %s 缺少必需列 %s" % (table, need))
    return names, types


def _is_numeric_type(decl):
    decl = (decl or "").upper()
    return any(t in decl for t in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC"))


def _json_default(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes_b64__": base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError("无法 JSON 序列化的值类型：%r" % type(value))


def _row_json(row, cols):
    obj = dict(zip(cols, row))
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=_json_default)


def _active_archive(conn, warehouse_code, table_name, month):
    row = conn.execute(
        "SELECT archive_id, deleted_at FROM cold_archive_manifest "
        "WHERE warehouse_code=? AND table_name=? AND month=? AND deleted_at IS NULL",
        (warehouse_code, table_name, month),
    ).fetchone()
    return row


def _validate_target(table, warehouse_code, month):
    if table not in ALLOWED_TABLES:
        raise ColdArchiveError("只能归档 %s，拒绝 %r" % ("/".join(ALLOWED_TABLES), table))
    if not isinstance(warehouse_code, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", warehouse_code or ""):
        raise ColdArchiveError("warehouse_code 不合法")
    return _month_bounds(month)


def _insert_manifest(conn, manifest, replaces_archive_id=None):
    conn.execute(
        "INSERT INTO cold_archive_manifest("
        "archive_id, warehouse_code, table_name, month, period_start, period_end, "
        "file_name, file_path, row_count, bytes, sha256, schema_version, columns_json, "
        "per_date_json, numeric_sums_json, created_at, created_by, retention_until, "
        "replaces_archive_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (manifest["archive_id"], manifest["warehouse_code"], manifest["table"], manifest["month"],
         manifest["period_start"], manifest["period_end"], manifest["file_name"],
         manifest["file_path"], manifest["row_count"], manifest["bytes"], manifest["sha256"],
         SCHEMA_VERSION, json.dumps(manifest["columns"], ensure_ascii=False),
         json.dumps(manifest["per_date"], ensure_ascii=False),
         json.dumps(manifest["numeric_sums"], ensure_ascii=False), manifest["created_at"],
         manifest.get("created_by") or "", manifest["retention_until"], replaces_archive_id))


def _write_export_files(db_path, warehouse_code, table, month, out_dir, created_at,
                        archive_id, file_stem, replaces_archive_id=None):
    """把归档文件写到新文件名（不覆盖旧文件），返回 manifest dict；不写账本。"""
    start, end = _month_bounds(month)
    file_name = file_stem + ".jsonl.gz"
    sidecar_name = file_stem + ".manifest.json"
    final_path = os.path.join(out_dir, file_name)
    sidecar_path = os.path.join(out_dir, sidecar_name)
    if os.path.exists(final_path) or os.path.exists(sidecar_path):
        raise ColdArchiveError("目标文件已存在，拒绝覆盖：%s" % final_path)

    ro = _connect_ro(db_path)
    try:
        cols, types = _table_columns(ro, table)
        numeric_cols = [c for c in cols if _is_numeric_type(types.get(c))]
        date_idx = cols.index("biz_date")
        numeric_idx = [(c, cols.index(c)) for c in numeric_cols]
        os.makedirs(out_dir, exist_ok=True)
        tmp_path = final_path + ".tmp-" + uuid.uuid4().hex[:8]
        header = {
            "_kind": "cold_archive_header",
            "schema_version": SCHEMA_VERSION,
            "warehouse_code": warehouse_code,
            "table": table,
            "month": month,
            "columns": cols,
            "created_at": created_at,
        }
        per_date = {}
        total_rows = 0
        numeric_totals = {c: 0 for c in numeric_cols}
        expected_cols = len(cols)
        try:
            with open(tmp_path, "wb") as raw:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0,
                                   compresslevel=6) as gz:
                    gz.write((json.dumps(header, ensure_ascii=False, separators=(",", ":"),
                                         sort_keys=True) + "\n").encode("utf-8"))
                    cur = ro.execute(
                        "SELECT * FROM %s WHERE warehouse_code=? AND biz_date>=? AND biz_date<? "
                        "ORDER BY biz_date, rowid" % table, (warehouse_code, start, end))
                    for row in cur:
                        if len(row) != expected_cols:
                            raise ColdArchiveError("源行列数与表结构不一致")
                        line = _row_json(row, cols)
                        gz.write((line + "\n").encode("utf-8"))
                        day = "" if row[date_idx] is None else str(row[date_idx])
                        entry = per_date.get(day)
                        if entry is None:
                            entry = {"rows": 0, "sha256": hashlib.sha256(),
                                     "numeric_sums": {c: 0 for c in numeric_cols}}
                            per_date[day] = entry
                        entry["rows"] += 1
                        entry["sha256"].update((line + "\n").encode("utf-8"))
                        for col, idx in numeric_idx:
                            val = row[idx]
                            if isinstance(val, (int, float)) and not isinstance(val, bool):
                                entry["numeric_sums"][col] += val
                                numeric_totals[col] += val
                        total_rows += 1
            raw_bytes = os.path.getsize(tmp_path)
            h = hashlib.sha256()
            with open(tmp_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            file_sha256 = h.hexdigest()
            per_date_out = {}
            for day in sorted(per_date):
                e = per_date[day]
                per_date_out[day] = {
                    "rows": e["rows"],
                    "sha256": e["sha256"].hexdigest(),
                    "numeric_sums": e["numeric_sums"],
                }
            manifest = {
                "archive_id": archive_id,
                "schema_version": SCHEMA_VERSION,
                "warehouse_code": warehouse_code,
                "table": table,
                "month": month,
                "period_start": start,
                "period_end": end,
                "file_name": file_name,
                "file_path": final_path,
                "manifest_file": sidecar_path,
                "row_count": total_rows,
                "bytes": raw_bytes,
                "sha256": file_sha256,
                "columns": cols,
                "numeric_sums": numeric_totals,
                "per_date": per_date_out,
                "created_at": created_at,
                "created_by": "",
                "retention_until": _retention_until(created_at),
                "replaces_archive_id": replaces_archive_id,
            }
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise
    finally:
        ro.close()

    try:
        with open(sidecar_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=1)
    except Exception:
        _remove_archive_files(manifest)
        raise
    return manifest


def export_month(db_path, warehouse_code, table, month, out_dir=None, created_by="", now=None):
    """把 (仓, 表, 自然月) 的原始行导出为 jsonl.gz + 同目录 manifest，并登记归档账本。

    返回 manifest dict（与 sidecar 文件同内容）。
    """
    start, end = _validate_target(table, warehouse_code, month)
    created_at = _now_str(now)
    if out_dir is None:
        out_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "cold_archive")
    out_dir = os.path.abspath(out_dir)
    base_name = "cold_%s_%s_%s" % (warehouse_code, TABLE_SHORT[table], month)
    archive_id = base_name + "-" + uuid.uuid4().hex[:6]

    rw = _connect_rw(db_path)
    try:
        existing = _active_archive(rw, warehouse_code, table, month)
        if existing is not None:
            raise ColdArchiveError(
                "该仓/表/月已有未删除归档 %s，拒绝重复导出；如确需重导，请使用 "
                "re-export --expect-archive-id 并填写 --reason/--by" % existing["archive_id"])
        manifest = _write_export_files(db_path, warehouse_code, table, month, out_dir, created_at,
                                       archive_id, base_name)
        manifest["created_by"] = created_by or ""
        try:
            with open(manifest["manifest_file"], "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, ensure_ascii=False, indent=1)
        except Exception:
            _remove_archive_files(manifest)
            raise
        try:
            with rw:
                _insert_manifest(rw, manifest)
                _audit(rw, "cold_archive_export", archive_id, {
                    "warehouse_code": warehouse_code, "table": table, "month": month,
                    "row_count": manifest["row_count"], "sha256": manifest["sha256"],
                    "file_name": manifest["file_name"], "created_by": created_by or "",
                }, by=created_by or "", ts=created_at)
        except sqlite3.IntegrityError as exc:
            _remove_archive_files(manifest)
            raise ColdArchiveError("该仓/表/月已有未删除归档（并发重复导出）：%s" % exc)
        except Exception:
            _remove_archive_files(manifest)
            raise
        return manifest
    finally:
        rw.close()


def void_archive(db_path, archive_id, reason, by, now=None):
    """受控作废单个归档：软标记 deleted_at，写操作人/原因/审计；幂等。"""
    if not archive_id:
        raise ColdArchiveError("archive_id 必填")
    by_c = _validate_by(by)
    reason_c = _validate_reason(reason)
    rw = _connect_rw(db_path)
    try:
        row = rw.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?", (archive_id,)).fetchone()
        if row is None:
            raise ColdArchiveError("归档不存在：%s" % archive_id)
        if row["deleted_at"]:
            out = _archive_row_dict(row)
            out["already_voided"] = True
            return out
        ts = _now_str(now)
        try:
            rw.execute("BEGIN IMMEDIATE")
            cur = rw.execute(
                "UPDATE cold_archive_manifest SET deleted_at=?, voided_by=?, void_reason=? "
                "WHERE archive_id=? AND deleted_at IS NULL", (ts, by_c, reason_c, archive_id))
            if cur.rowcount != 1:
                raise ColdArchiveError("并发冲突：归档状态已变化，作废未生效：%s" % archive_id)
            _audit(rw, "cold_archive_void", archive_id, {
                "reason": reason_c, "by": by_c, "warehouse_code": row["warehouse_code"],
                "table_name": row["table_name"], "month": row["month"], "deleted_at": ts,
                "replaced_by": None, "sha256": row["sha256"],
            }, by=by_c, ts=ts)
            rw.execute("COMMIT")
        except ColdArchiveError:
            try:
                rw.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                rw.execute("ROLLBACK")
            except Exception:
                pass
            raise ColdArchiveError("作废归档事务失败，已回滚：%s: %s" % (type(exc).__name__, exc))
        row = rw.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?", (archive_id,)).fetchone()
        out = _archive_row_dict(row)
        out["already_voided"] = False
        return out
    finally:
        rw.close()


def re_export_month(db_path, warehouse_code, table, month, expect_archive_id, reason, by,
                    out_dir=None, now=None):
    """受控重导：先完整导出新归档并深度校验（含数值重算），通过后在同一事务里
    软作废旧 active 并登记新归档；任何失败保留旧 active 与旧文件。

    expect_archive_id 必须等于当前 active archive_id；重复调用会明确报错而不是重复替换。
    """
    start, end = _validate_target(table, warehouse_code, month)
    by_c = _validate_by(by)
    reason_c = _validate_reason(reason)
    if not expect_archive_id:
        raise ColdArchiveError("--expect-archive-id 必填：必须明确要作废的当前 active 归档")
    created_at = _now_str(now)
    if out_dir is None:
        out_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "cold_archive")
    out_dir = os.path.abspath(out_dir)
    base_name = "cold_%s_%s_%s" % (warehouse_code, TABLE_SHORT[table], month)
    new_archive_id = base_name + "-" + uuid.uuid4().hex[:6]

    rw = _connect_rw(db_path)
    manifest = None
    try:
        old = rw.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?",
                         (expect_archive_id,)).fetchone()
        if old is None:
            raise ColdArchiveError("要作废的归档不存在：%s" % expect_archive_id)
        if (old["warehouse_code"] != warehouse_code or old["table_name"] != table
                or old["month"] != month):
            raise ColdArchiveError(
                "归档 %s 不属于 %s/%s/%s，拒绝重导"
                % (expect_archive_id, warehouse_code, table, month))
        if old["deleted_at"]:
            active = _active_archive(rw, warehouse_code, table, month)
            raise ColdArchiveError(
                "归档 %s 已于 %s 作废，拒绝重复重导（当前 active：%s）"
                % (expect_archive_id, old["deleted_at"],
                   active["archive_id"] if active is not None else "无"))
        active = _active_archive(rw, warehouse_code, table, month)
        if active is None:
            raise ColdArchiveError("该仓/表/月当前没有 active 归档，拒绝重导；请使用 export")
        if active["archive_id"] != expect_archive_id:
            raise ColdArchiveError(
                "当前 active 归档为 %s，不是期望的 %s；拒绝重导（不产生双 active）"
                % (active["archive_id"], expect_archive_id))

        # 新归档使用独立文件名（archive_id），旧文件原样保留
        try:
            manifest = _write_export_files(
                db_path, warehouse_code, table, month, out_dir, created_at,
                new_archive_id, new_archive_id, replaces_archive_id=expect_archive_id)
        except ColdArchiveError:
            raise
        except OSError as exc:
            raise ColdArchiveError(
                "导出新归档文件失败，旧归档保持 active：%s: %s" % (type(exc).__name__, exc))
        manifest["created_by"] = by_c
        try:
            with open(manifest["manifest_file"], "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, ensure_ascii=False, indent=1)
        except Exception as exc:
            _remove_archive_files(manifest)
            manifest = None
            raise ColdArchiveError(
                "写入新归档 manifest 失败，旧归档保持 active：%s: %s"
                % (type(exc).__name__, exc))

        try:
            v = _verify_manifest_dict(manifest, deep=True)
            if not v.get("ok"):
                raise ColdArchiveError(
                    "新归档校验未通过，拒绝作废旧归档（旧归档保持 active）：%s"
                    % "; ".join(v.get("problems") or []))
            try:
                rw.execute("BEGIN IMMEDIATE")
                current = rw.execute(
                    "SELECT archive_id FROM cold_archive_manifest WHERE warehouse_code=? "
                    "AND table_name=? AND month=? AND deleted_at IS NULL",
                    (warehouse_code, table, month)).fetchall()
                if len(current) != 1 or current[0]["archive_id"] != expect_archive_id:
                    active_ids = ",".join(r["archive_id"] for r in current) or "无"
                    raise ColdArchiveError(
                        "并发冲突：active 归档已变化（当前 %s），拒绝重导并保留旧归档"
                        % active_ids)
                # 导出到替换之间存在时间窗；在持有写锁的事务内逐日重算当前库行数与行哈希，
                # 确认导出后源表没有任何新增/删除/字段变化，否则拒绝替换（旧 active 不动）。
                stale = _live_snapshot_problems(rw, warehouse_code, table, month, manifest)
                if stale:
                    raise ColdArchiveError(
                        "新归档与当前库不一致（导出后数据已变化），拒绝替换并保留旧归档 active：%s"
                        % "；".join(stale[:10]))
                cur = rw.execute(
                    "UPDATE cold_archive_manifest SET deleted_at=?, voided_by=?, void_reason=?, "
                    "replaced_by=? WHERE archive_id=? AND deleted_at IS NULL",
                    (created_at, by_c, reason_c, new_archive_id, expect_archive_id))
                if cur.rowcount != 1:
                    raise ColdArchiveError("并发冲突：旧归档作废未生效：%s" % expect_archive_id)
                _insert_manifest(rw, manifest, replaces_archive_id=expect_archive_id)
                _audit(rw, "cold_archive_void", expect_archive_id, {
                    "reason": reason_c, "by": by_c, "warehouse_code": warehouse_code,
                    "table_name": table, "month": month, "deleted_at": created_at,
                    "replaced_by": new_archive_id, "sha256": old["sha256"],
                }, by=by_c, ts=created_at)
                _audit(rw, "cold_archive_reexport", new_archive_id, {
                    "reason": reason_c, "by": by_c, "replaced_archive_id": expect_archive_id,
                    "old_sha256": old["sha256"], "new_sha256": manifest["sha256"],
                    "warehouse_code": warehouse_code, "table_name": table, "month": month,
                    "row_count": manifest["row_count"],
                }, by=by_c, ts=created_at)
                rw.execute("COMMIT")
            except ColdArchiveError:
                try:
                    rw.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            except Exception as exc:
                try:
                    rw.execute("ROLLBACK")
                except Exception:
                    pass
                raise ColdArchiveError(
                    "替换归档事务失败，已回滚并保留旧归档 active：%s: %s"
                    % (type(exc).__name__, exc))
        except Exception:
            _remove_archive_files(manifest)
            manifest = None
            raise
        result = dict(manifest)
        result["old_archive_id"] = expect_archive_id
        result["voided_at"] = created_at
        return result
    finally:
        rw.close()


def ack_archive(db_path, archive_id, copied_to, ack_by="", now=None):
    """登记“已由人工拷到盘外”：写 offsite_ack_at/by/copied_to，幂等。

    只登记，不验证远端拷贝；offsite_ack_at 为空时后续 cleanup 必须跳过。
    """
    if not archive_id:
        raise ColdArchiveError("archive_id 必填")
    copied_to = (copied_to or "").strip()
    if not copied_to:
        raise ColdArchiveError("--copied-to 必填：请写清盘外位置（如 外接盘/路径 或 另一台电脑名）")
    ack_at = _now_str(now)
    by = (ack_by or os.environ.get("USERNAME") or os.environ.get("USER") or "operator").strip() or "operator"
    rw = _connect_rw(db_path)
    try:
        row = rw.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?", (archive_id,)).fetchone()
        if row is None:
            raise ColdArchiveError("归档不存在：%s" % archive_id)
        if row["deleted_at"]:
            raise ColdArchiveError("归档已标记删除（deleted_at=%s），拒绝再登记盘外确认" % row["deleted_at"])
        if row["offsite_ack_at"]:
            out = dict(row)
            out["already_acked"] = True
            out.pop("per_date_json", None)
            return out
        changed = 0
        with rw:
            cur = rw.execute(
                "UPDATE cold_archive_manifest SET offsite_ack_at=?, offsite_ack_by=?, offsite_copied_to=? "
                "WHERE archive_id=? AND offsite_ack_at IS NULL",
                (ack_at, by, copied_to, archive_id))
            changed = cur.rowcount
            if changed == 1:
                _audit(rw, "cold_archive_ack", archive_id, {
                    "copied_to": copied_to, "ack_by": by, "ack_at": ack_at,
                }, by=by, ts=ack_at)
        row = rw.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?", (archive_id,)).fetchone()
        out = dict(row)
        out["already_acked"] = (changed != 1)
        out.pop("per_date_json", None)
        return out
    finally:
        rw.close()


def _archive_row_dict(row):
    out = dict(row)
    for key in ("columns_json", "per_date_json", "numeric_sums_json"):
        raw = out.pop(key, None)
        if raw:
            try:
                out[key[:-5] if key != "columns_json" else "columns"] = json.loads(raw)
            except (ValueError, TypeError):
                out[key] = raw
    return out


def _row_get(row, key, default=None):
    try:
        if key in row.keys():
            return row[key]
    except Exception:
        pass
    return default


def _sums_close(cur_sums, arch_sums):
    """与 cleanup 同口径：逐列比对数值合计（浮点容 0.01 或相对 1e-6）。"""
    if not isinstance(cur_sums, dict) or not isinstance(arch_sums, dict):
        return False
    for col, cur in cur_sums.items():
        if col not in arch_sums:
            return False
        old = arch_sums.get(col) or 0
        if isinstance(cur, bool) or isinstance(old, bool):
            return False
        if isinstance(cur, float) or isinstance(old, float):
            try:
                if abs(float(cur) - float(old)) > max(0.01, abs(float(old)) * 1e-6):
                    return False
            except (TypeError, ValueError):
                return False
        elif cur != old:
            return False
    for col in arch_sums:
        if col not in cur_sums:
            return False
    return True


def _live_snapshot_problems(conn, warehouse_code, table, month, manifest):
    """在替换事务内逐日重算当前库行数与行内容 sha256，确认与刚导出的新归档完全一致。

    使用与导出相同的列清单、行序（biz_date, rowid）与 JSON 序列化，因此能发现导出后
    任意字段变化（不仅是行数/数值合计变化）。返回问题列表；空列表表示当前库快照一致。
    """
    cols = list(manifest.get("columns") or [])
    live_cols, _types = _table_columns(conn, table)
    if list(live_cols) != cols:
        return ["源表列结构在导出后已变化"]
    start, end = _month_bounds(month)
    expected = manifest.get("per_date") or {}
    seen = {}
    cur = conn.execute(
        "SELECT * FROM %s WHERE warehouse_code=? AND biz_date>=? AND biz_date<? "
        "ORDER BY biz_date, rowid" % table, (warehouse_code, start, end))
    for row in cur:
        day = "" if row["biz_date"] is None else str(row["biz_date"])
        entry = seen.get(day)
        if entry is None:
            entry = {"rows": 0, "sha256": hashlib.sha256()}
            seen[day] = entry
        entry["rows"] += 1
        entry["sha256"].update((_row_json(row, cols) + "\n").encode("utf-8"))
    problems = []
    for day in sorted(set(expected) | set(seen)):
        exp = expected.get(day)
        got = seen.get(day)
        label = day or "空日期"
        if exp is None:
            problems.append("当前库出现归档外日期 %s（%d 行）" % (label, got["rows"]))
            continue
        if got is None:
            problems.append("当前库缺少归档日期 %s" % label)
            continue
        if int(exp.get("rows", -1)) != got["rows"]:
            problems.append("日期 %s 行数变化（归档 %s / 当前 %d）"
                            % (label, exp.get("rows"), got["rows"]))
        if exp.get("sha256") != got["sha256"].hexdigest():
            problems.append("日期 %s 行内容已变化" % label)
    return problems


def _verify_manifest_dict(manifest, deep=False):
    """按 manifest dict 校验归档文件；deep=True 时逐行重算行数、逐日 sha256 与数值列合计。"""
    problems = []
    result = {
        "archive_id": manifest.get("archive_id"), "ok": True, "problems": problems,
        "file_path": manifest.get("file_path"), "expected_sha256": manifest.get("sha256"),
        "expected_bytes": manifest.get("bytes"), "expected_rows": manifest.get("row_count"),
        "offsite_ack_at": manifest.get("offsite_ack_at"), "deleted_at": manifest.get("deleted_at"),
    }
    for key in ("voided_by", "void_reason", "replaced_by", "replaces_archive_id"):
        if key in manifest:
            result[key] = manifest.get(key)
    path = manifest.get("file_path")
    if not path or not os.path.exists(path):
        problems.append("文件不存在：%s" % path)
        result["ok"] = False
        return result
    actual_bytes = os.path.getsize(path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    actual_sha = h.hexdigest()
    result["actual_sha256"] = actual_sha
    result["actual_bytes"] = actual_bytes
    if actual_bytes != manifest.get("bytes"):
        problems.append("字节数不一致：expected=%s actual=%s" % (manifest.get("bytes"), actual_bytes))
    if actual_sha != manifest.get("sha256"):
        problems.append("sha256 不一致")
    if deep:
        try:
            expected_cols = manifest.get("columns") or []
            expected_per_date = manifest.get("per_date") or {}
            expected_total = manifest.get("numeric_sums") or {}
            numeric_keys = set(expected_total.keys())
            for info in expected_per_date.values():
                if isinstance(info, dict):
                    numeric_keys.update((info.get("numeric_sums") or {}).keys())
            numeric_keys = sorted(numeric_keys)
            n = 0
            first = True
            seen_dates = {}
            day_hashes = {}
            day_sums = {}
            total_sums = {k: 0 for k in numeric_keys}
            cols_mismatch_reported = False
            with gzip.open(path, "rb") as gz:
                for raw in gz:
                    try:
                        obj = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        problems.append("gzip/jsonl 读取失败：%s" % exc)
                        break
                    if first:
                        first = False
                        if not isinstance(obj, dict) or obj.get("_kind") != "cold_archive_header":
                            problems.append("首行不是归档头")
                        elif obj.get("warehouse_code") != manifest.get("warehouse_code") or \
                                obj.get("table") != manifest.get("table"):
                            problems.append("归档头中的仓/表与账本不一致")
                        elif obj.get("schema_version") != manifest.get("schema_version"):
                            problems.append("归档头中的 schema_version 与账本不一致")
                        elif obj.get("columns") != expected_cols:
                            problems.append("归档头中的列清单与账本不一致")
                        elif obj.get("month") != manifest.get("month"):
                            problems.append("归档头中的月份与账本不一致")
                        continue
                    n += 1
                    if not isinstance(obj, dict):
                        problems.append("第 %s 行不是 JSON 对象" % n)
                        break
                    if not cols_mismatch_reported and (
                            len(obj) != len(expected_cols) or set(obj.keys()) != set(expected_cols)):
                        problems.append("行字段与归档列清单不一致（首个：第 %s 行）" % n)
                        cols_mismatch_reported = True
                    day = obj.get("biz_date")
                    day = "" if day is None else str(day)
                    seen_dates[day] = seen_dates.get(day, 0) + 1
                    if day not in day_hashes:
                        day_hashes[day] = hashlib.sha256()
                        day_sums[day] = {k: 0 for k in numeric_keys}
                    day_hashes[day].update(raw)
                    for key in numeric_keys:
                        val = obj.get(key)
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            day_sums[day][key] += val
                            total_sums[key] += val
            if first:
                problems.append("归档文件为空（缺头行）")
            if n != manifest.get("row_count"):
                problems.append("行数不一致：expected=%s actual=%s" % (manifest.get("row_count"), n))
            for day, info in expected_per_date.items():
                if not isinstance(info, dict):
                    continue
                if seen_dates.get(day, 0) != info.get("rows"):
                    problems.append("逐日行数不一致 %s：expected=%s actual=%s"
                                    % (day, info.get("rows"), seen_dates.get(day, 0)))
                expected_sha = info.get("sha256")
                if expected_sha and day in day_hashes:
                    actual_day_sha = day_hashes[day].hexdigest()
                    if actual_day_sha != expected_sha:
                        problems.append("逐日 sha256 不一致 %s" % day)
                if not _sums_close(day_sums.get(day, {}), info.get("numeric_sums") or {}):
                    problems.append("逐日数值列合计不一致 %s" % day)
            extra = set(seen_dates) - set(expected_per_date)
            if extra:
                problems.append("出现账本未记录的日期：%s" % ",".join(sorted(extra)))
            if not _sums_close(total_sums, expected_total):
                problems.append("数值列合计不一致（顶层 numeric_sums）")
            result["deep_rows"] = n
            result["deep_numeric_sums_checked"] = True
        except (OSError, ValueError, EOFError) as exc:
            problems.append("gzip/jsonl 读取失败：%s" % exc)
    result["ok"] = not problems
    return result


def list_archives(db_path, warehouse_code=None, table_name=None):
    ro = _connect_ro(db_path)
    try:
        try:
            sql = "SELECT * FROM cold_archive_manifest WHERE 1=1"
            args = []
            if warehouse_code:
                sql += " AND warehouse_code=?"
                args.append(warehouse_code)
            if table_name:
                sql += " AND table_name=?"
                args.append(table_name)
            sql += " ORDER BY created_at, archive_id"
            rows = ro.execute(sql, args).fetchall()
        except sqlite3.OperationalError as exc:
            raise ColdArchiveError("归档账本表不可读（数据库可能尚未迁移）：%s" % exc)
        return [_archive_row_dict(r) for r in rows]
    finally:
        ro.close()


def verify_archive(db_path, archive_id, deep=False):
    """校验归档文件：存在性、字节数、sha256；deep=True 时逐行核对头/行数/逐日行数/
    逐日 sha256，并重算逐日及顶层 numeric_sums。"""
    ro = _connect_ro(db_path)
    try:
        row = ro.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?", (archive_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        ro.close()
        raise ColdArchiveError("归档账本表不可读（数据库可能尚未迁移）：%s" % exc)
    ro.close()
    if row is None:
        raise ColdArchiveError("归档不存在：%s" % archive_id)
    manifest = {
        "archive_id": row["archive_id"],
        "warehouse_code": row["warehouse_code"],
        "table": row["table_name"],
        "month": row["month"],
        "schema_version": row["schema_version"],
        "file_path": row["file_path"],
        "bytes": row["bytes"],
        "sha256": row["sha256"],
        "row_count": row["row_count"],
        "columns": json.loads(row["columns_json"]),
        "per_date": json.loads(row["per_date_json"]),
        "numeric_sums": json.loads(row["numeric_sums_json"] or "{}"),
        "offsite_ack_at": row["offsite_ack_at"],
        "deleted_at": row["deleted_at"],
        "voided_by": _row_get(row, "voided_by"),
        "void_reason": _row_get(row, "void_reason"),
        "replaced_by": _row_get(row, "replaced_by"),
        "replaces_archive_id": _row_get(row, "replaces_archive_id"),
    }
    return _verify_manifest_dict(manifest, deep=deep)


def restore_month(db_path, archive_id, out_db, table_name=None):
    """把一份归档 jsonl.gz 导入一个**独立的临时 SQLite 文件**（只用于审计/争议/重算，不写生产库）。

    - 先校验 sha256/字节数并逐行核对头与行数，校验失败拒绝恢复；
    - out_db 必须不存在（避免覆盖任何现有文件）；不会修改 dashboard.db；
    - 恢复表默认名 restore_<ship|inbound>_<YYYY-MM>（连字符换下划线），并写 _cold_restore_meta 元数据。
    返回 dict：out_db, table, row_count, archive_id, sha256。
    """
    if not out_db:
        raise ColdArchiveError("out_db（临时库文件路径）必填")
    out_db = os.path.abspath(out_db)
    if os.path.exists(out_db):
        raise ColdArchiveError("目标临时库已存在，拒绝覆盖：%s" % out_db)
    v = verify_archive(db_path, archive_id, deep=True)
    if not v.get("ok"):
        raise ColdArchiveError("归档校验未通过，拒绝恢复：%s" % "; ".join(v.get("problems") or []))
    ro = _connect_ro(db_path)
    try:
        row = ro.execute("SELECT * FROM cold_archive_manifest WHERE archive_id=?", (archive_id,)).fetchone()
    finally:
        ro.close()
    cols = json.loads(row["columns_json"])
    table = table_name or ("restore_%s_%s" % (TABLE_SHORT[row["table_name"]], row["month"].replace("-", "_")))
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise ColdArchiveError("恢复表名不合法：%r" % table)
    parent = os.path.dirname(out_db)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(out_db, timeout=30)
    try:
        quoted = ", ".join('"%s"' % c.replace('"', '""') for c in cols)
        with conn:
            conn.execute('CREATE TABLE "%s" (%s)' % (table, quoted))
            placeholders = ",".join("?" for _ in cols)
            insert_sql = 'INSERT INTO "%s" (%s) VALUES (%s)' % (table, quoted, placeholders)
            n = 0
            with gzip.open(row["file_path"], "rt", encoding="utf-8") as gz:
                first = True
                for line in gz:
                    obj = json.loads(line)
                    if first:
                        first = False
                        continue
                    conn.execute(insert_sql, [obj.get(c) for c in cols])
                    n += 1
            conn.execute('CREATE INDEX IF NOT EXISTS "%s_wh_biz" ON "%s"(warehouse_code, biz_date)'
                         % (table, table))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _cold_restore_meta (archive_id TEXT PRIMARY KEY, "
                "table_name TEXT, month TEXT, row_count INTEGER, sha256 TEXT, schema_version INTEGER, "
                "restored_at TEXT)")
            conn.execute(
                "INSERT OR REPLACE INTO _cold_restore_meta VALUES(?,?,?,?,?,?,?)",
                (archive_id, row["table_name"], row["month"], n, row["sha256"], row["schema_version"],
                 _now_str()))
        conn.commit()
        return {"out_db": out_db, "table": table, "row_count": n, "archive_id": archive_id,
                "sha256": row["sha256"], "schema_version": row["schema_version"]}
    except Exception:
        conn.close()
        try:
            if os.path.exists(out_db):
                os.remove(out_db)
        except OSError:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass
