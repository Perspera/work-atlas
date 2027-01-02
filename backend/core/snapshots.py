# -*- coding: utf-8 -*-
"""状态快照数据集（dm_snapshots.db）：未收结余 / 箱状态 / 已装箱未发运。

三个数据集都是“只保留最新一次”的整仓快照：同一数据集/仓库在一个事务内
DELETE + 批量 INSERT + 更新版本行，失败整体回滚，旧快照保持不动。它与主业务库
物理分离（WAL 独立库），主库只保留 dm_ledger_applies 审计与 data_versions 版本号。
"""
import os
import sqlite3

from backend.core import db


class SnapshotError(ValueError):
    """快照数据集写入校验失败。"""


DATASETS = {
    "unreceived_balance": {
        "table": "dm_unreceived_balance",
        "columns": ["asn_no", "sku", "asn_type", "ext_prefix", "entry_dt",
                    "qty_expected", "qty_received", "asn_status", "ext_no",
                    "box_count", "load_count"],
        "numeric": ["qty_expected", "qty_received", "box_count", "load_count"],
        "nullable_numeric": ["box_count", "load_count"],
        # 旧批次发布前抓取的行没有这四个补数字段；允许缺省落库为 NULL。
        "optional_columns": ["asn_status", "ext_no", "box_count", "load_count"],
        "key_fields": ["asn_no", "sku"],
    },
    "box_status": {
        "table": "dm_box_status",
        "columns": ["load_id", "box_no", "load_time", "plate_no", "confirm_status",
                    "arrival_time", "sku", "qty", "qty_received", "asn_status", "asn_open_qty"],
        "numeric": ["qty", "qty_received", "asn_open_qty"],
        # 旧批次发布前抓取的行没有 ASN 状态/未收结余字段；允许缺省落库为 NULL。
        "optional_columns": ["asn_status", "asn_open_qty"],
        # NULL 表示旧快照未知（走未收结余兜底），0 表示已核对 ASNDETAIL 无未收行。
        "nullable_numeric": ["asn_open_qty"],
        "key_fields": ["box_no", "sku"],
    },
    "box_unshipped": {
        "table": "dm_box_unshipped",
        "columns": ["biz_date", "box_no", "load_no", "sku", "qty",
                    "external_no", "load_time"],
        "numeric": ["qty"],
        "key_fields": ["box_no", "sku"],
    },
}

ALERT_KEYS = (
    "transit_unconfirmed_overdue",   # 在途超期未确认（天）
    "box_unshipped_overdue",         # 已装箱超期未发运（天）
    "arrived_not_received_overdue",  # 已到货超 48 小时未收完（小时）
    "unreceived_overdue",            # 未收订单超期（天）
    "pending_putaway_overdue",       # 已收货超期未上架（天）
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS dm_snapshot_versions (
  dataset TEXT NOT NULL,
  warehouse_code TEXT NOT NULL,
  snapshot_at TEXT NOT NULL,
  row_count INTEGER NOT NULL DEFAULT 0,
  digest TEXT NOT NULL DEFAULT '',
  batch_run_id TEXT NOT NULL DEFAULT '',
  window_start TEXT NOT NULL DEFAULT '',
  window_end TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (dataset, warehouse_code)
);
CREATE TABLE IF NOT EXISTS dm_unreceived_balance (
  warehouse_code TEXT NOT NULL,
  asn_no TEXT NOT NULL,
  sku TEXT NOT NULL,
  asn_type TEXT,
  ext_prefix TEXT,
  entry_dt TEXT,
  qty_expected REAL NOT NULL DEFAULT 0,
  qty_received REAL NOT NULL DEFAULT 0,
  asn_status TEXT,
  ext_no TEXT,
  box_count REAL,
  load_count REAL,
  qty_open REAL NOT NULL DEFAULT 0,
  snapshot_at TEXT NOT NULL,
  PRIMARY KEY (warehouse_code, asn_no, sku)
);
CREATE INDEX IF NOT EXISTS idx_unreceived_wh_entry ON dm_unreceived_balance(warehouse_code, entry_dt);
CREATE INDEX IF NOT EXISTS idx_unreceived_wh_source ON dm_unreceived_balance(warehouse_code, ext_prefix, asn_type);
CREATE TABLE IF NOT EXISTS dm_box_status (
  warehouse_code TEXT NOT NULL,
  load_id TEXT,
  box_no TEXT NOT NULL,
  load_time TEXT,
  plate_no TEXT,
  confirm_status TEXT,
  arrival_time TEXT,
  sku TEXT NOT NULL,
  qty REAL NOT NULL DEFAULT 0,
  qty_received REAL NOT NULL DEFAULT 0,
  asn_status TEXT,
  asn_open_qty REAL,
  snapshot_at TEXT NOT NULL,
  PRIMARY KEY (warehouse_code, box_no, sku)
);
CREATE INDEX IF NOT EXISTS idx_box_status_wh_load ON dm_box_status(warehouse_code, load_time);
CREATE INDEX IF NOT EXISTS idx_box_status_wh_confirm ON dm_box_status(warehouse_code, confirm_status);
CREATE TABLE IF NOT EXISTS dm_box_unshipped (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT,
  box_no TEXT NOT NULL,
  load_no TEXT,
  sku TEXT NOT NULL,
  qty REAL NOT NULL DEFAULT 0,
  external_no TEXT,
  load_time TEXT,
  snapshot_at TEXT NOT NULL,
  PRIMARY KEY (warehouse_code, box_no, sku)
);
CREATE INDEX IF NOT EXISTS idx_box_unshipped_wh ON dm_box_unshipped(warehouse_code);
CREATE TABLE IF NOT EXISTS dm_alert_config (
  warehouse_code TEXT NOT NULL,
  alert_key TEXT NOT NULL,
  threshold_value REAL NOT NULL,
  threshold_unit TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (warehouse_code, alert_key)
);
-- 已确认生效的每仓阈值副本：只由“确认”动作从 dm_alert_config 复制写入，
-- 入库总览的预警计算只读这张表，草稿保存不影响已生效口径。
CREATE TABLE IF NOT EXISTS dm_alert_active (
  warehouse_code TEXT NOT NULL,
  alert_key TEXT NOT NULL,
  threshold_value REAL NOT NULL,
  threshold_unit TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (warehouse_code, alert_key)
);
CREATE TABLE IF NOT EXISTS dm_alert_confirmations (
  warehouse_code TEXT PRIMARY KEY,
  confirmed_at TEXT NOT NULL DEFAULT '',
  confirmed_by TEXT NOT NULL DEFAULT '',
  confirmed_by_name TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 0
);
"""


def snapshot_db_path():
    """快照库与主库同目录；DM_SNAPSHOT_FILE 可显式覆盖（测试隔离用）。"""
    if "DM_SNAPSHOT_FILE" in os.environ:
        value = str(os.environ.get("DM_SNAPSHOT_FILE") or "").strip()
        if value:
            return value
    return os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "dm_snapshots.db")


def connect(readonly=False, path=None):
    target = path or snapshot_db_path()
    if readonly:
        conn = sqlite3.connect("file:%s?mode=ro" % target, uri=True, timeout=20)
        conn.row_factory = sqlite3.Row
        return conn
    parent = os.path.dirname(os.path.abspath(target))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    conn = sqlite3.connect(target, timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=20000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn):
    """老快照库补列（CREATE TABLE IF NOT EXISTS 不会补列）。"""
    existing = set(row[1] for row in conn.execute("PRAGMA table_info(dm_unreceived_balance)").fetchall())
    for name, column_type in (("asn_status", "TEXT"), ("ext_no", "TEXT"),
                              ("box_count", "REAL"), ("load_count", "REAL")):
        if name not in existing:
            conn.execute("ALTER TABLE dm_unreceived_balance ADD COLUMN %s %s" % (name, column_type))
    box_existing = set(row[1] for row in conn.execute("PRAGMA table_info(dm_box_status)").fetchall())
    for name, column_type in (("asn_status", "TEXT"), ("asn_open_qty", "REAL")):
        if name not in box_existing:
            conn.execute("ALTER TABLE dm_box_status ADD COLUMN %s %s" % (name, column_type))


def ensure_schema(path=None):
    conn = connect(path=path)
    conn.close()


def _num(value, where):
    if value is None or value == "":
        return 0.0
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise SnapshotError("%s 不是数值：%r" % (where, value))
    if out != out or out in (float("inf"), float("-inf")):
        raise SnapshotError("%s 不是有限数值" % where)
    return out


def validate_rows(dataset, rows):
    """把 runner 规范化后的行转成快照表的值列表，并核对键唯一。"""
    spec = DATASETS.get(dataset)
    if spec is None:
        raise SnapshotError("未知快照数据集：%s" % dataset)
    expected = list(spec["columns"])
    numeric = set(spec["numeric"])
    nullable_numeric = set(spec.get("nullable_numeric") or [])
    optional_columns = set(spec.get("optional_columns") or [])
    allowed = set(expected)
    required = allowed - optional_columns
    seen = set()
    out = []
    for index, row in enumerate(rows):
        row_keys = set(row.keys()) if isinstance(row, dict) else set()
        if (not isinstance(row, dict) or not required.issubset(row_keys)
                or not row_keys.issubset(allowed)):
            raise SnapshotError("快照 %s 第 %s 行字段与数据集定义不一致" % (dataset, index + 1))
        key = tuple(str(row.get(k) if row.get(k) is not None else "") for k in spec["key_fields"])
        if not any(key):
            raise SnapshotError("快照 %s 第 %s 行业务键为空" % (dataset, index + 1))
        if key in seen:
            raise SnapshotError("快照 %s 第 %s 行出现重复业务键：%s" % (dataset, index + 1, key))
        seen.add(key)
        values = []
        for name in expected:
            value = row.get(name)
            if name in numeric:
                if name in nullable_numeric and (value is None or value == ""):
                    values.append(None)
                else:
                    values.append(_num(value, "%s.%s" % (dataset, name)))
            else:
                values.append(None if value is None else str(value))
        out.append(values)
    return out


def replace_snapshot(dataset, warehouse_code, rows, batch, path=None):
    """整仓替换一个数据集；返回落账计数。调用方已校验行摘要/批次状态。"""
    spec = DATASETS.get(dataset)
    if spec is None:
        raise SnapshotError("未知快照数据集：%s" % dataset)
    rows = list(rows)
    values = validate_rows(dataset, rows)
    now = db.now_str()
    conn = connect(path=path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        preserved = {}
        missing_columns = []
        if dataset == "box_status":
            missing_columns = [
                name for name in ("asn_status", "asn_open_qty")
                if any(isinstance(row, dict) and name not in row for row in rows)
            ]
            if missing_columns:
                # 远端同步机仍是用升级前 manifest 的旧版本：旧批次缺少 ASN 状态/未收结余列，
                # 替换时保留上一次已回填/已同步的值，避免列被清空或整仓退回未知。
                for old in conn.execute(
                        "SELECT box_no, sku, asn_status, asn_open_qty FROM dm_box_status "
                        "WHERE warehouse_code=? AND (asn_status IS NOT NULL OR asn_open_qty IS NOT NULL)",
                        (warehouse_code,)).fetchall():
                    preserved[(str(old["box_no"]), str(old["sku"]))] = {
                        "asn_status": old["asn_status"], "asn_open_qty": old["asn_open_qty"],
                    }
        column_index = {name: index for index, name in enumerate(spec["columns"])}
        conn.execute("DELETE FROM %s WHERE warehouse_code=?" % spec["table"], (warehouse_code,))
        if values:
            if dataset == "unreceived_balance":
                placeholders = ", ".join(["?"] * (len(spec["columns"]) + 3))
                sql = "INSERT INTO %s(warehouse_code, %s, qty_open, snapshot_at) VALUES(%s)" % (
                    spec["table"], ", ".join(spec["columns"]), placeholders)
            else:
                placeholders = ", ".join(["?"] * (len(spec["columns"]) + 2))
                sql = "INSERT INTO %s(warehouse_code, %s, snapshot_at) VALUES(%s)" % (
                    spec["table"], ", ".join(spec["columns"]), placeholders)
            payload = []
            for row, source in zip(values, rows):
                if dataset == "unreceived_balance":
                    outgoing = list(row)
                    expected = _num(row[5], "qty_expected")
                    received = _num(row[6], "qty_received")
                    outgoing.append(round(max(0.0, expected - received), 4))
                    payload.append([warehouse_code] + outgoing + [now])
                else:
                    outgoing = list(row)
                    if dataset == "box_status" and isinstance(source, dict) and missing_columns:
                        key = (str(source.get("box_no") if source.get("box_no") is not None else ""),
                               str(source.get("sku") if source.get("sku") is not None else ""))
                        old = preserved.get(key) or {}
                        for name in missing_columns:
                            if name not in source:
                                outgoing[column_index[name]] = old.get(name)
                    payload.append([warehouse_code] + outgoing + [now])
            conn.executemany(sql, payload)
        conn.execute(
            "INSERT INTO dm_snapshot_versions(dataset, warehouse_code, snapshot_at, row_count, "
            "digest, batch_run_id, window_start, window_end) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(dataset, warehouse_code) DO UPDATE SET snapshot_at=excluded.snapshot_at, "
            "row_count=excluded.row_count, digest=excluded.digest, batch_run_id=excluded.batch_run_id, "
            "window_start=excluded.window_start, window_end=excluded.window_end",
            (dataset, warehouse_code, now, len(values), str(batch.get("rows_sha256") or ""),
             str(batch.get("run_id") or ""), str(batch.get("window_start") or ""),
             str(batch.get("window_end") or "")),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    return {
        "incoming_rows": len(values), "inserted": len(values), "updated": 0,
        "taken_over": 0, "frozen_legacy": 0, "frozen_dm": 0, "unchanged": 0,
        "snapshot_rows": len(values), "snapshot_replaced": True,
    }


def versions(warehouse_codes=None, path=None):
    conn = connect(readonly=True, path=path)
    try:
        if warehouse_codes:
            marks = ",".join(["?"] * len(warehouse_codes))
            rows = conn.execute(
                "SELECT * FROM dm_snapshot_versions WHERE warehouse_code IN (%s)" % marks,
                list(warehouse_codes),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM dm_snapshot_versions").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()
