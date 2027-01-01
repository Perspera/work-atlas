# -*- coding: utf-8 -*-
"""按“单头终态、明细未作业”口径回填历史发运行状态。

口径：
- 单头状态为 120 关闭 / 125 作废 / 98 外部取消 / 99 内部取消，且组内全部明细
  都还处于拣货前未作业状态时，报表“状态”显示单头状态；
- 只要明细已经进入作业/发运状态，仍显示明细状态（与原报表一致）。

用法：
    python -m tools.dm_sync.backfill_ship_status --dry-run --profile <id> \\
        --start "2026-10-01 00:00:00" --end "2027-01-02 00:00:00" --map-out map.json
    python -m tools.dm_sync.backfill_ship_status --apply-map map.json --db <db> --apply

默认只读演练；只有显式传 --apply 才写数据库。写库时同一事务内更新
ship_lines.status、推进 data_version 并写审计，不修改 updated_at。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "tools.dm_sync"

from . import registry  # noqa: E402
from .datadrive_profiles import resolve_datadrive_profile  # noqa: E402
from .mcp_client import StreamableHttpMcpClient  # noqa: E402

DEFAULT_DB = Path(__file__).resolve().parents[2] / "data" / "dashboard.db"
PAGE_SIZE = 5000

HEADER_TERMINAL_CODES = ("120", "125", "98", "99")
HEADER_TERMINAL_STATUSES = ("关闭", "作废", "外部取消", "内部取消")
UNWORKED_DETAIL_CODES = (
    "00", "02", "04", "08", "09", "10", "100", "11", "12", "13", "130",
    "14", "17", "18", "19",
)
UNWORKED_DETAIL_STATUSES = (
    "空订单", "外部创建", "内部创建", "已转换", "未开始", "已审核", "暂挂",
    "已部分预先分配", "预先分配", "已发放给仓库计划员", "已审核下发",
    "已部分分配", "已分配", "已替代", "已发放",
)
BACKFILL_ACTION = "ship.backfill_status"


class BackfillError(RuntimeError):
    pass


def _quote_list(values):
    return ",".join("'%s'" % value for value in values)


def build_source_sql(schema, start, end):
    """按仓/半开时间窗查询“单头终态 + 明细未作业”的发运键与单头状态。"""
    return (
        "SELECT Q.WMS_NO, Q.LINE_NO, Q.ORDER_DATE, Q.STATUS "
        "FROM ("
        "SELECT o.SONO AS WMS_NO, od.SOLINENUMBER AS LINE_NO, "
        "to_char(max(o.ENTRYDT), 'yyyy-mm-dd') AS ORDER_DATE, "
        "max(hst.description) AS STATUS "
        "FROM {schema}.SODETAIL OD "
        "JOIN {schema}.SO O ON od.SONO = o.SONO "
        "JOIN {schema}.SOSTATUSSETUP HST ON o.status = hst.code "
        "WHERE o.ENTRYDT >= TO_DATE('{start}', 'yyyy-mm-dd hh24:mi:ss') "
        "AND o.ENTRYDT < TO_DATE('{end}', 'yyyy-mm-dd hh24:mi:ss') "
        "AND o.status IN ({header_codes}) "
        "AND od.status IN ({detail_codes}) "
        "AND (EXISTS (SELECT 1 FROM {schema}.TASKDETAIL TD "
        "WHERE TD.ORDERKEY = od.SONO AND TD.ORDERLINENUMBER = od.SOLINENUMBER AND TD.status = 9) "
        "OR NOT EXISTS (SELECT 1 FROM {schema}.TASKDETAIL TD9 "
        "WHERE TD9.ORDERKEY = od.SONO AND TD9.ORDERLINENUMBER = od.SOLINENUMBER AND TD9.status = 9)) "
        "GROUP BY o.SONO, od.SOLINENUMBER"
        ") Q"
    ).format(
        schema=schema,
        start=start.strftime("%Y-%m-%d %H:%M:%S"),
        end=end.strftime("%Y-%m-%d %H:%M:%S"),
        header_codes=_quote_list(HEADER_TERMINAL_CODES),
        detail_codes=_quote_list(UNWORKED_DETAIL_CODES),
    )


def _row_value(row, name):
    if isinstance(row, dict):
        for key in (name, name.upper(), name.lower()):
            if key in row:
                return row[key]
        raise BackfillError("DataDrive 返回行缺少列 %s：%r" % (name, row))
    raise BackfillError("DataDrive 返回行不是对象：%r" % (row,))


def _parse_time(value, end_of_range=False):
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = dt.datetime.strptime(text, fmt)
            if fmt == "%Y-%m-%d" and end_of_range:
                parsed += dt.timedelta(days=1)
            return parsed
        except ValueError:
            continue
    raise BackfillError("时间格式不支持（应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS）：%s" % value)


def _connect_readonly(path):
    db_path = str(Path(path).resolve()).replace("\\", "/")
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _candidate_rows(db_path, warehouse_codes=None):
    conn = _connect_readonly(db_path)
    try:
        placeholders = ",".join("?" * len(UNWORKED_DETAIL_STATUSES))
        sql = (
            "SELECT id, warehouse_code, wms_no, line_no, status, order_date "
            "FROM ship_lines WHERE TRIM(COALESCE(status, '')) IN (%s)" % placeholders
        )
        params = list(UNWORKED_DETAIL_STATUSES)
        if warehouse_codes:
            sql += " AND warehouse_code IN (%s)" % ",".join("?" * len(warehouse_codes))
            params.extend(warehouse_codes)
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def _candidate_ranges(rows):
    by_wh = {}
    for row in rows:
        wh = str(row.get("warehouse_code") or "").strip()
        date = str(row.get("order_date") or "").strip()
        if not wh or not date:
            continue
        item = by_wh.setdefault(wh, {"min": date, "max": date, "count": 0})
        item["count"] += 1
        if date < item["min"]:
            item["min"] = date
        if date > item["max"]:
            item["max"] = date
    return by_wh


def _fetch_slice(client, schema, ds_id, start, end, out):
    sql = build_source_sql(schema, start, end)
    rows = client.query_direct(sql, int(ds_id), PAGE_SIZE, timeout=120.0)
    if not isinstance(rows, list):
        raise BackfillError("DataDrive 返回的行集不是列表")
    if len(rows) > PAGE_SIZE:
        raise BackfillError(
            "DataDrive 返回 %d 行，超过单次安全上限 %d" % (len(rows), PAGE_SIZE)
        )
    if len(rows) < PAGE_SIZE:
        for row in rows:
            wms_no = str(_row_value(row, "WMS_NO") or "").strip()
            line_no = str(_row_value(row, "LINE_NO") or "").strip()
            order_date = str(_row_value(row, "ORDER_DATE") or "").strip()
            status = str(_row_value(row, "STATUS") or "").strip()
            if not wms_no or not line_no or not status:
                raise BackfillError("DataDrive 返回了空键或空状态：%r" % (row,))
            key = (wms_no, line_no)
            previous = out.get(key)
            if previous is not None and previous["status"] != status:
                raise BackfillError("同一发运行在源库出现不同单头状态：%s %s" % key)
            out[key] = {"wms_no": wms_no, "line_no": line_no,
                        "source_order_date": order_date, "status": status}
        return
    if end - start <= dt.timedelta(minutes=1):
        raise BackfillError(
            "单分钟窗口仍返回满页 %d 行，无法确认是否被截断：%s %s..%s"
            % (PAGE_SIZE, schema, start, end)
        )
    mid = start + (end - start) / 2
    _fetch_slice(client, schema, ds_id, start, mid, out)
    _fetch_slice(client, schema, ds_id, mid, end, out)


def _make_client(profile_id):
    profile = resolve_datadrive_profile(profile_id=profile_id)
    if profile is None:
        raise BackfillError("未找到 DataDrive 员工档案，请通过 --profile 指定可用档案")
    client = StreamableHttpMcpClient(
        url=profile.mcp_url, token=profile.token, timeout=120.0,
    )
    client.initialize()
    return client


def _build_plan_from_source(db_path, warehouse_codes, profile_id, start, end):
    warehouses = registry.load_warehouses()
    by_code = {item["code"]: item for item in warehouses}
    if warehouse_codes:
        unknown = [code for code in warehouse_codes if code not in by_code]
        if unknown:
            raise BackfillError("未知仓库编码：%s" % ", ".join(unknown))
    rows = _candidate_rows(db_path, warehouse_codes)
    ranges = _candidate_ranges(rows)
    if not ranges:
        return []
    if start is None:
        start = _parse_time(min(item["min"] for item in ranges.values()))
    if end is None:
        end = _parse_time(max(item["max"] for item in ranges.values()), end_of_range=True)
    if end <= start:
        raise BackfillError("回填时间窗必须满足 end > start")
    client = _make_client(profile_id)
    changes = []
    for code in sorted(ranges):
        item = by_code[code]
        source_map = {}
        _fetch_slice(client, item["schema"], item.get("ds_id", 5), start, end, source_map)
        for (wms_no, line_no), found in sorted(source_map.items()):
            changes.append({
                "warehouse_code": code,
                "wms_no": wms_no,
                "line_no": line_no,
                "old_status": list(UNWORKED_DETAIL_STATUSES),
                "new_status": found["status"],
                "source_order_date": found["source_order_date"],
            })
    return changes


def _load_map(path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    changes = payload.get("changes") if isinstance(payload, dict) else None
    if not isinstance(changes, list):
        raise BackfillError("回填映射文件缺少 changes 列表：%s" % path)
    return changes


def _apply_changes(db_path, changes, apply=False):
    path = Path(db_path)
    if not path.is_file():
        raise BackfillError("数据库不存在：%s" % path)
    mapping = {}
    for item in changes:
        try:
            key = (str(item["warehouse_code"]).strip(),
                   str(item["wms_no"]).strip(), str(item["line_no"]).strip())
            new_status = str(item["new_status"]).strip()
        except (KeyError, TypeError) as exc:
            raise BackfillError("回填映射行缺少字段：%s" % exc) from None
        if not new_status:
            raise BackfillError("回填映射存在空 new_status：%r" % (item,))
        if new_status not in HEADER_TERMINAL_STATUSES:
            raise BackfillError(
                "回填映射的 new_status 不是单头终态（%s）：%r"
                % ("/".join(HEADER_TERMINAL_STATUSES), new_status)
            )
        previous = mapping.get(key)
        if previous is not None and previous != new_status:
            raise BackfillError("回填映射同一键存在冲突：%s" % (key,))
        mapping[key] = new_status

    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        # 与读取连接一致：避免 SQLite 为排序/触发器临时文件在不可写 TEMP 下失败。
        conn.execute("PRAGMA temp_store=MEMORY")
        placeholders = ",".join("?" * len(UNWORKED_DETAIL_STATUSES))
        candidates = conn.execute(
            "SELECT id, warehouse_code, wms_no, line_no, status FROM ship_lines "
            "WHERE TRIM(COALESCE(status, '')) IN (%s)" % placeholders,
            list(UNWORKED_DETAIL_STATUSES),
        ).fetchall()
        by_status = {}
        matched_keys = set()
        rows_by_wh = {}
        for row in candidates:
            key = (str(row["warehouse_code"] or "").strip(),
                   str(row["wms_no"] or "").strip(), str(row["line_no"] or "").strip())
            new_status = mapping.get(key)
            if not new_status:
                continue
            old_status = str(row["status"] or "").strip()
            if old_status == new_status:
                matched_keys.add(key)
                continue
            matched_keys.add(key)
            by_status.setdefault(new_status, []).append(row["id"])
            rows_by_wh[key[0]] = rows_by_wh.get(key[0], 0) + 1
        result = {
            "db": str(path),
            "mapping_keys": len(mapping),
            "target_candidates": len(candidates),
            "matched_keys": len(matched_keys),
            "rows_to_update": sum(len(ids) for ids in by_status.values()),
            "by_status": {status: len(ids) for status, ids in sorted(by_status.items())},
            "by_warehouse": dict(sorted(rows_by_wh.items())),
            "applied": False,
        }
        if not apply:
            return result
        if not by_status:
            result["applied"] = True
            return result

        from backend.core import db as core_db

        conn.execute("BEGIN IMMEDIATE")
        try:
            for new_status, ids in sorted(by_status.items()):
                conn.executemany(
                    "UPDATE ship_lines SET status=? WHERE id=?",
                    [(new_status, row_id) for row_id in ids],
                )
            core_db.bump_version(
                conn, scopes=["warehouse:%s" % code for code in sorted(rows_by_wh)]
            )
            detail = (
                "rows=%d matched_keys=%d mapping_keys=%d warehouses=%s by_status=%s updated_at=unchanged"
                % (result["rows_to_update"], result["matched_keys"], result["mapping_keys"],
                   ",".join(sorted(rows_by_wh)),
                   json.dumps(result["by_status"], ensure_ascii=False, sort_keys=True))
            )
            core_db.audit(
                conn, None, "", BACKFILL_ACTION,
                "ship_lines",
                detail,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        result["applied"] = True
        return result
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="发运单头/明细状态历史回填")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="目标 SQLite 数据库路径")
    parser.add_argument("--profile", default=None, help="DataDrive 员工档案 ID")
    parser.add_argument("--warehouse", action="append", default=None,
                        help="只处理指定仓库编码，可重复")
    parser.add_argument("--start", default=None, help="源库起始时间（含）")
    parser.add_argument("--end", default=None, help="源库结束时间（不含）")
    parser.add_argument("--map-out", default=None, help="把回填映射写到 JSON 文件")
    parser.add_argument("--apply-map", default=None, help="使用已有 JSON 映射，不访问 DataDrive")
    parser.add_argument("--apply", action="store_true", help="真正写入目标数据库")
    args = parser.parse_args(argv)

    if args.apply_map:
        changes = _load_map(args.apply_map)
    else:
        if args.warehouse and args.start is None:
            # 指定仓库时仍以目标库该仓候选行的日期范围为准；也可显式传 --start/--end。
            pass
        changes = _build_plan_from_source(
            args.db,
            args.warehouse,
            args.profile,
            _parse_time(args.start) if args.start else None,
            _parse_time(args.end) if args.end else None,
        )
    if args.map_out:
        out = Path(args.map_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "version": 1,
            "rule": "header_terminal_codes=%s; unworked_detail_codes=%s" % (
                ",".join(HEADER_TERMINAL_CODES), ",".join(UNWORKED_DETAIL_CODES)),
            "changes": changes,
        }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    result = _apply_changes(args.db, changes, apply=args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BackfillError as exc:
        print("回填失败：%s" % exc, file=sys.stderr)
        sys.exit(2)
